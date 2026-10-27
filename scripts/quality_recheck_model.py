"""Build independent semantic-recheck tasks for the quality-control flow.

This module prepares a review handoff only. It does not invoke a model, verify
model identity, or grant human/professional approval.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from job_contract import canonical_json
from workflow_contract import WorkflowError, validate_workflow_document


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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
