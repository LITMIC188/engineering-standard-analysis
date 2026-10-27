"""Build independent semantic-recheck tasks for the quality-control flow.

This module prepares a review handoff only. It does not invoke a model, verify
model identity, or grant human/professional approval.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from job_contract import canonical_json, resolve_local_path
from workflow_contract import (
    WorkflowError,
    load_workflow_request,
    validate_workflow_document,
)
from workflow_task import validate_task_execution


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_lineage(
    execution_kind: str,
    input_kind: str,
    test_only: bool,
    allow_controlled_test: bool,
) -> None:
    if input_kind == "synthetic":
        if not test_only:
            raise WorkflowError(
                "invalid_model_context",
                "Synthetic model-task inputs must retain test_only lineage.",
            )
        if not allow_controlled_test:
            raise WorkflowError(
                "controlled_test_forbidden",
                "Synthetic model-task inputs require explicit controlled-test authorization.",
            )
    elif test_only:
        raise WorkflowError(
            "invalid_model_context",
            "User-provided model-task inputs cannot be marked test_only.",
        )
    if execution_kind == "controlled_test" and input_kind != "synthetic":
        raise WorkflowError(
            "controlled_test_forbidden",
            "Controlled execution requires synthetic test-only input lineage.",
        )


def _validate_context(context: dict[str, Any]) -> None:
    validate_workflow_document(context, "quality_recheck_model_context")

    expected_identity = _sha256(
        canonical_json(
            [context["standard_id"], context["edition"], context["source_sha256"]]
        )
    )
    if context["input_identity"] != expected_identity:
        raise WorkflowError(
            "invalid_model_context",
            "Model recheck input identity does not match the registered source fields.",
        )

    categories = context["check_categories"]
    if categories != sorted(set(categories)):
        raise WorkflowError(
            "invalid_model_context",
            "Model recheck categories must be sorted and unique.",
        )

    pause_ids = [event["event_id"] for event in context["pause_event_refs"]]
    if len(pause_ids) != len(set(pause_ids)):
        raise WorkflowError(
            "invalid_model_context",
            "Model recheck pause references must not repeat an event ID.",
        )

    item_ids: set[str] = set()
    source_sha256 = context["source_sha256"]
    for item in context["items"]:
        item_id = item["item_id"]
        if item_id in item_ids:
            raise WorkflowError(
                "invalid_model_context",
                "Model recheck items must have unique item IDs.",
            )
        item_ids.add(item_id)

        source_text = item["source_text"]
        source_digest = item["source_text_sha256"]
        if source_text is None:
            if source_digest is not None:
                raise WorkflowError(
                    "invalid_model_context",
                    "Unavailable original PDF text must not carry a text hash.",
                )
            if context["stage_kind"] != "source":
                raise WorkflowError(
                    "invalid_model_context",
                    "Only source rechecks may omit unavailable original PDF text.",
                )
        elif _sha256(source_text.encode("utf-8")) != source_digest:
            raise WorkflowError(
                "invalid_model_context",
                "Source text hash does not match its UTF-8 content.",
            )

        revision_text = item["revision_text"]
        if _sha256(revision_text.encode("utf-8")) != item["revision_text_sha256"]:
            raise WorkflowError(
                "invalid_model_context",
                "Revision text hash does not match its UTF-8 content.",
            )

        locator = item["source_locator"]
        pdf_path = Path(locator["pdf_path"])
        if not pdf_path.is_absolute() or locator["pdf_sha256"] != source_sha256:
            raise WorkflowError(
                "invalid_model_context",
                "Source locator must bind an absolute path to the registered PDF hash.",
            )
        if ("image_path" in locator) != ("image_sha256" in locator):
            raise WorkflowError(
                "invalid_model_context",
                "An image locator requires both its path and SHA256.",
            )
        if "image_path" in locator and not Path(locator["image_path"]).is_absolute():
            raise WorkflowError(
                "invalid_model_context",
                "Image locator paths must be absolute.",
            )


def build_model_task(
    context: dict[str, Any],
    *,
    task_id: str,
    expected_producer: dict[str, Any],
    allow_controlled_test: bool,
) -> dict[str, Any]:
    """Create a hash-bound, independent semantic-review task.

    The caller supplies a context already reconstructed from validated quality
    ancestors. No destination stage ID or main-task explanation is accepted.
    """
    _validate_context(context)
    if not isinstance(task_id, str) or not task_id.strip():
        raise WorkflowError("invalid_model_task", "task_id must be non-empty.")
    if (
        not isinstance(expected_producer, dict)
        or set(expected_producer) != {"model", "effort", "role"}
        or any(
            not isinstance(expected_producer[key], str)
            or not expected_producer[key].strip()
            for key in ("model", "effort", "role")
        )
    ):
        raise WorkflowError(
            "invalid_model_task",
            "expected_producer must identify model, effort, and role.",
        )
    if not isinstance(allow_controlled_test, bool):
        raise WorkflowError(
            "invalid_model_task", "allow_controlled_test must be a boolean."
        )

    execution_kind = context["source_execution_kind"]
    input_kind = context["input_kind"]
    test_only = context["test_only"]
    _validate_lineage(execution_kind, input_kind, test_only, allow_controlled_test)

    task: dict[str, Any] = {
        "schema_version": "1.0",
        "task_id": task_id,
        "task_kind": "semantic_review",
        "prompt_version": "quality-recheck-1.0",
        "expected_producer": dict(expected_producer),
        "execution_kind": execution_kind,
        "input_kind": input_kind,
        "test_only": test_only,
        "allow_controlled_test": allow_controlled_test,
        "context": context,
        "input_sha256": _sha256(canonical_json(context)),
    }
    task["request_sha256"] = _sha256(canonical_json(task))
    validate_workflow_document(task, "quality_recheck_model_task")
    return task


def _validate_task_signature(task: dict[str, Any]) -> None:
    validate_workflow_document(task, "quality_recheck_model_task")
    _validate_context(task["context"])
    if task["execution_kind"] != task["context"]["source_execution_kind"]:
        raise WorkflowError(
            "model_task_signature_mismatch",
            "Task execution_kind differs from its source execution lineage.",
        )
    if task["input_kind"] != task["context"]["input_kind"] or task["test_only"] != task["context"]["test_only"]:
        raise WorkflowError(
            "model_task_signature_mismatch",
            "Task input lineage differs from its context.",
        )
    _validate_lineage(
        task["execution_kind"],
        task["input_kind"],
        task["test_only"],
        task["allow_controlled_test"],
    )
    if _sha256(canonical_json(task["context"])) != task["input_sha256"]:
        raise WorkflowError(
            "model_task_signature_mismatch",
            "Task input_sha256 does not match its canonical context.",
        )
    expected_request_sha256 = _sha256(
        canonical_json({key: value for key, value in task.items() if key != "request_sha256"})
    )
    if expected_request_sha256 != task["request_sha256"]:
        raise WorkflowError(
            "model_task_signature_mismatch",
            "Task request_sha256 does not match its canonical contents.",
        )


def _validate_span(span: Any, text: str | None, *, label: str) -> None:
    if text is None or text == "":
        if span is not None:
            raise WorkflowError(
                "model_result_span_invalid",
                f"{label} must be null when that text side has no content.",
            )
        return
    if not isinstance(span, dict):
        raise WorkflowError(
            "model_result_span_invalid",
            f"{label} must identify a span in the available text.",
        )
    start, end, quote = span["start"], span["end"], span["quote"]
    if end <= start or end > len(text) or not quote or text[start:end] != quote:
        raise WorkflowError(
            "model_result_span_invalid",
            f"{label} does not match its exact Unicode codepoint span.",
        )


def _validate_result_coverage(
    task: dict[str, Any], result: dict[str, Any], trace: dict[str, Any] | None
) -> tuple[list[dict[str, Any]], bool, bool]:
    context = task["context"]
    expected_items = context["items"]
    expected_ids = [item["item_id"] for item in expected_items]
    result_items = result["result"]["items"]
    result_ids = [item["item_id"] for item in result_items]
    if len(result_ids) != len(set(result_ids)) or set(result_ids) != set(expected_ids):
        raise WorkflowError(
            "model_result_scope_mismatch",
            "Model result must cover each full-population task item exactly once.",
        )

    expected_categories = context["check_categories"]
    result_by_id = {item["item_id"]: item for item in result_items}
    item_context = {item["item_id"]: item for item in expected_items}
    normalized_items: list[dict[str, Any]] = []
    any_finding = False
    any_unresolved = False
    for item_id in expected_ids:
        row = result_by_id[item_id]
        checks = row["checks"]
        categories = [check["category"] for check in checks]
        if len(categories) != len(set(categories)) or set(categories) != set(expected_categories):
            raise WorkflowError(
                "model_result_scope_mismatch",
                "Every model result item must cover each requested category exactly once.",
            )
        check_by_category = {check["category"]: check for check in checks}
        ordered_checks: list[dict[str, Any]] = []
        item = item_context[item_id]
        for category in expected_categories:
            check = check_by_category[category]
            if check["status"] == "unresolved":
                any_unresolved = True
            findings = check["findings"]
            if findings:
                any_finding = True
            for finding in findings:
                if finding["category"] != category:
                    raise WorkflowError(
                        "model_result_scope_mismatch",
                        "Finding category must match its enclosing item check.",
                    )
                _validate_span(finding["source_span"], item["source_text"], label="source_span")
                _validate_span(finding["revision_span"], item["revision_text"], label="revision_span")
                if trace is None:
                    raise WorkflowError(
                        "trace_invalid",
                        "Model findings require a validated execution trace.",
                    )
                for evidence_ref in finding["evidence_refs"]:
                    if (
                        evidence_ref["kind"] != "bound_task_execution"
                        or evidence_ref["task_id"] != task["task_id"]
                        or evidence_ref["task_ref"] != trace["task_ref"]
                    ):
                        raise WorkflowError(
                            "trace_invalid",
                            "Finding evidence must alias this task's validated execution trace.",
                        )
            ordered_checks.append(
                {
                    "category": category,
                    "status": check["status"],
                    "findings": findings,
                }
            )
        normalized_items.append({"item_id": item_id, "checks": ordered_checks})

    return normalized_items, any_finding, any_unresolved


def evaluate_model_result(task: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Validate a full-population model result and summarize its evidence.

    A bound trace establishes a file-linked task execution record only. It does
    not authenticate the model account, establish human review, or grant
    professional approval.
    """
    _validate_task_signature(task)
    validate_workflow_document(result, "quality_recheck_model_result")
    for key in ("task_id", "task_kind", "request_sha256", "input_sha256"):
        if result[key] != task[key]:
            raise WorkflowError(
                "result_task_mismatch",
                "Model result task or signature fields differ from the exported task.",
            )
    producer = result["producer"]
    expected_producer = task["expected_producer"]
    if producer["model"] != expected_producer["model"] or producer["effort"] != expected_producer["effort"]:
        raise WorkflowError(
            "producer_mismatch",
            "Model result producer differs from the requested reviewer.",
        )

    evidence_bound = validate_task_execution(task, result)
    trace: dict[str, Any] | None = None
    if evidence_bound:
        trace_ref = result["evidence_refs"][0]
        trace = load_workflow_request(
            resolve_local_path(trace_ref["path"], require_exists=True), "workflow_trace"
        )

    items, any_finding, any_unresolved = _validate_result_coverage(task, result, trace)
    if not evidence_bound:
        status = "waiting_model"
    elif any_finding:
        status = "new_defect"
    elif any_unresolved:
        status = "unresolved"
    else:
        status = "clear"

    test_only = task["test_only"]
    aggregate_execution_kind = "controlled_test" if test_only else "actual_local"
    report = {
        "schema_version": "1.0",
        "task_id": task["task_id"],
        "task_kind": task["task_kind"],
        "status": status,
        "population_ids": [item["item_id"] for item in task["context"]["items"]],
        "population_sha256": task["context"]["population_sha256"],
        "items": items,
        "provenance": {
            "source_execution_kind": task["execution_kind"],
            "model_execution_kind": producer["execution_kind"] if evidence_bound else None,
            "aggregate_execution_kind": aggregate_execution_kind,
            "expected_producer": expected_producer,
        },
        "execution_evidence_status": "record_bound_not_authenticated" if evidence_bound else "not_observed",
        "evidence_refs": result["evidence_refs"] if evidence_bound else [],
        "test_only": test_only,
        "human_reviewed": False,
        "professional_approval": False,
    }
    validate_workflow_document(report, "quality_recheck_model_report")
    return report
