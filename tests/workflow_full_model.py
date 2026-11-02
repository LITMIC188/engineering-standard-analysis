"""Controlled model handoff artifacts for the retained synthetic workflow harness."""

from __future__ import annotations

import hashlib
from typing import Any

from tests.workflow_full_driver import Scenario, canonical, digest


def write_model_result(ctx: Scenario, task_doc: dict[str, Any], result_body: dict[str, Any], label: str):
    """Write a trace-bound synthetic model result for a real exported task."""
    expected = task_doc["expected_producer"]
    task_ref = f"codex-agent:controlled-test-fixture-{ctx.label}-{label}"
    task_id = task_doc["task_id"]
    task_kind = task_doc["task_kind"]
    result_sha = hashlib.sha256(canonical(result_body)).hexdigest()
    trace_base = {"task_ref": task_ref, "turn_or_call_id": f"synthetic-{ctx.label}-{label}",
        "model": expected["model"], "effort": expected["effort"], "task_id": task_id,
        "task_kind": task_kind, "request_sha256": task_doc["request_sha256"],
        "result_content_sha256": result_sha, "evidence_kind": "test_only"}
    raw_path = ctx.store(f"{label}-model-raw.json", trace_base)
    trace = {"schema_version": "1.0", "capture_method": "codex_subagent_tool", **trace_base,
        "captured_at": "2026-10-23T00:00:00Z", "raw_record": {"path": str(raw_path), "sha256": digest(raw_path)}}
    trace_path = ctx.store(f"{label}-model-trace.json", trace)
    result = {"schema_version": "1.0", "task_id": task_id, "task_kind": task_kind,
        "request_sha256": task_doc["request_sha256"], "input_sha256": task_doc["input_sha256"],
        "producer": {"execution_kind": "controlled_test", "model": expected["model"],
                     "effort": expected["effort"], "task_ref": task_ref},
        "result": result_body,
        "evidence_refs": [{"kind": "codex_task_trace", "path": str(trace_path), "sha256": digest(trace_path)}]}
    return ctx.store(f"{label}-model-result.json", result)
