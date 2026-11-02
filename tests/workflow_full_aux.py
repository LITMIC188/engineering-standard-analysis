"""Workflow-CLI helpers for the auxiliary stages of the synthetic full run."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _manifest(ctx: Any) -> Path:
    return ctx.manifest_path


def build_reference(ctx: Any, core: dict[str, Any]) -> Path:
    """Run the reference availability check through the public workflow CLI."""
    manifest = _manifest(ctx)
    source_review = core["source_review_stage"]
    requirements = core["requirements_stage"]
    catalog = ctx.store("reference-catalog.json", {"schema_version": "1.0", "references": []})
    request = ctx.request("reference-check", source_review_stage_manifest_path=str(source_review),
                          requirements_stage_manifest_path=str(requirements),
                          reference_catalog_path=str(catalog), allow_controlled_test=True)
    _, response = ctx.phase("reference-check", [{"node_id": "reference", "command_kind": "reference_check",
        "depends_on": [], "request": request, "input_refs": []}])
    return ctx.output(response, "reference")


def _write_history_inputs(ctx: Any) -> tuple[Path, Path, str]:
    manifest = _read(ctx.manifest_path)
    source_path = Path(manifest["source_pdf"])
    source_sha = hashlib.sha256(source_path.read_bytes()).hexdigest()
    evidence = ctx.store("history-evidence.json", {"evidence_kind": "test_only", "fixture": ctx.label})
    evidence_hash = hashlib.sha256(evidence.read_bytes()).hexdigest()
    batch = {
        "schema_version": "1.0", "batch_id": f"synthetic-history-{ctx.lang}",
        "standard_id": manifest["standard_id"], "edition": manifest["edition"],
        "source_sha256": source_sha,
        "source_evidence": {"path": str(source_path), "sha256": source_sha},
        "counts": {"translation_blocks": 0, "requirements": 0},
        "batch_acceptance": {"status": "accepted", "evidence": [{"path": str(evidence), "sha256": evidence_hash}]},
        "machine_check": {"status": "not_performed", "evidence": []},
        "open_facts": [],
        "professional_review": {"status": "not_signed", "evidence": []},
    }
    mapping = {"schema_version": "1.0", "batch_id": batch["batch_id"],
               "open_fact_mappings": []}
    return ctx.store("history-batch.json", batch), ctx.store("history-mapping.json", mapping), source_sha


def _run_goldset(ctx: Any, core: dict[str, Any]) -> dict[str, Path]:
    """Export and freeze a test-only goldset; never label it as H1."""
    export_fields: dict[str, Any] = {"requirements_stage_manifest_path": str(core["requirements_stage"]),
                                     "allow_controlled_test": True}
    semantic_stage = core.get("semantic_stage")
    if semantic_stage is None:
        export_fields["source_only"] = True
    else:
        export_fields["semantic_stage_manifest_path"] = str(semantic_stage)
    export_request = ctx.request("goldset-export", **export_fields)
    _, exported = ctx.phase("goldset-export", [{"node_id": "goldset-export", "command_kind": "goldset_export",
        "depends_on": [], "request": export_request, "input_refs": []}])
    export_dir = ctx.output(exported, "goldset-export").parent
    samples = _read(export_dir / "samples.json")
    sample_rows = samples.get("samples", [])
    if not sample_rows:
        raise AssertionError("Goldset export must retain at least one source-bound sample.")
    # One explicitly test-only negative annotation makes the controlled fixture
    # evaluable; remaining labels stay uncertain and no label is represented as H1.
    answers = [{"sample_id": row["sample_id"], "uncertain": index != 0, "expected_findings": []}
               for index, row in enumerate(sample_rows)]
    from tests.workflow_full_driver import canonical
    annotation = {"schema_version": "1.0", "samples_sha256": hashlib.sha256(canonical(samples)).hexdigest(),
                  "test_only": True, "human_confirmed": False, "answers": answers}
    annotations = ctx.store("goldset-test-annotations.json", annotation)
    freeze_request = ctx.request("goldset-freeze", export_stage_manifest_path=str(export_dir / "stage-manifest.json"),
        annotations_path=str(annotations), task_id=ctx.stage("blind-test-task"), test_only=True,
        expected_producer={"model": "fixture-model", "effort": "medium", "role": "reviewer"},
        allow_controlled_test=True)
    _, frozen = ctx.phase("goldset-freeze", [{"node_id": "goldset-freeze", "command_kind": "goldset_freeze",
        "depends_on": [], "request": freeze_request, "input_refs": []}])
    freeze_dir = ctx.output(frozen, "goldset-freeze").parent
    blind = _read(freeze_dir / "blind-input.json")
    model_result = {"samples": [{"sample_id": item["sample_id"], "findings": []}
                                 for item in blind["samples"]]}
    from tests.workflow_full_model import write_model_result
    result_path = write_model_result(ctx, blind, model_result, "goldset-blind-evaluation")
    eval_request = ctx.request("goldset-evaluate", freeze_stage_manifest_path=str(freeze_dir / "stage-manifest.json"),
        result_path=str(result_path), allow_controlled_test=True)
    _, evaluated = ctx.phase("goldset-evaluate", [{"node_id": "goldset-evaluate", "command_kind": "goldset_evaluate",
        "depends_on": [], "request": eval_request, "input_refs": []}])
    eval_dir = ctx.output(evaluated, "goldset-evaluate").parent
    evaluation_report = _read(eval_dir / "evaluation-report.json")
    if evaluation_report.get("status") != "scored" or evaluation_report.get("test_only") is not True:
        raise AssertionError("Controlled goldset evaluation must be scored and explicitly test_only.")
    return {"export_stage": export_dir, "freeze_stage": freeze_dir, "evaluation_stage": eval_dir,
            "evaluation_report": eval_dir / "evaluation-report.json", "evaluation": evaluation_report,
            "blind_input": freeze_dir / "blind-input.json", "answers": freeze_dir / "answers.json"}


def _run_activity(ctx: Any) -> tuple[Path, dict[str, Any]]:
    """Ask the activity CLI to report honestly on absent real-world activity."""
    common = {"manifest_path": str(ctx.manifest_path),
        "software_version": "synthetic-workflow-fixture", "scope_id": "full-synthetic",
        "delivery_endpoint": "test-vault", "cold_run": True, "evidence_kind": "test_only",
        "completed": False, "completion_evidence_ref": ""}
    baseline = {**common, "run_id": ctx.stage("synthetic-baseline-no-activity")}
    candidate = {**common, "run_id": ctx.stage("synthetic-candidate-no-activity")}
    output = ctx.root / "jobs" / ctx.job_id / "activity-report.json"
    request = ctx.store("activity-report-request.json", {"schema_version": "1.0",
        "baseline_runs": [baseline], "candidate_runs": [candidate], "output_path": str(output)})
    activity_request = _read(request)
    _, response = ctx.phase("activity-report", [{"node_id": "activity-report", "command_kind": "activity_report",
        "depends_on": [], "request": activity_request, "input_refs": []}], expected_exit=2,
        expected_status="blocked")
    report = _read(output)
    if report.get("status") != "insufficient_evidence" or report.get("evidence_kind") != "test_only":
        raise AssertionError("Synthetic activity inputs must remain insufficient and test_only.")
    return output, {"workflow_response": response, "report": report}


def _run_cache_inspect(ctx: Any) -> tuple[Path, dict[str, Any]]:
    """Inspect a cold/warm workflow request and retain cache lineage evidence."""
    manifest = str(ctx.manifest_path)
    base = {"schema_version": "1.0", "job_root": str(ctx.job_root), "policy_path": str(ctx.policy_path),
            "manifest_path": manifest, "cache_mode": "read_write"}
    cold_node = {"node_id": "cache-cold", "command_kind": "source_text", "depends_on": [],
        "request": {"schema_version": "1.0", "manifest_path": manifest, "stage_id": ctx.stage("cache-cold"),
                    "source_lang": ctx.lang, "input_kind": "synthetic"}, "input_refs": []}
    cold_request_path, cold_response = ctx.phase("cache-cold-workflow", [cold_node], cache_mode="read_write")
    cold = next(node for node in cold_response["nodes"] if node["node_id"] == "cache-cold")
    warm_node = {**cold_node, "node_id": "cache-warm", "request": {**cold_node["request"], "stage_id": ctx.stage("cache-warm")}}
    warm_req = {**base, "run_id": ctx.stage("cache-warm-workflow"), "nodes": [warm_node]}
    warm_path = ctx.store("cache-warm-workflow.json", warm_req)
    ctx.invoke("plan", warm_path)
    warm_response = ctx.invoke("run", warm_path)
    warm = next(node for node in warm_response["nodes"] if node["node_id"] == "cache-warm")
    if warm.get("cache_status") != "hit" or warm.get("output_paths") != cold.get("output_paths"):
        raise AssertionError("Warm cache run must reuse the exact cold output paths and metadata.")
    inspect_input = {**base, "run_id": ctx.stage("cache-inspect-input"), "manifest_path": manifest,
                     "cache_mode": "off", "nodes": [cold_node]}
    inspect_node = {"node_id": "inspect", "command_kind": "workflow_cache_inspect", "depends_on": [],
                    "request": inspect_input, "input_refs": []}
    inspect_request_path, response = ctx.phase("cache-inspect-workflow", [inspect_node])
    cache_evidence = ctx.store("cache-observation.json", {"cold_request": str(cold_request_path),
        "warm_request": str(warm_path), "cold_node": cold, "warm_node": warm,
        "inspect_response": response})
    return cache_evidence, {"cold_request": cold_request_path, "warm_request": warm_path,
                            "cold_node": cold, "warm_node": warm, "inspection": response}


def build_aux(ctx: Any, core: dict[str, Any], review: dict[str, Any]) -> dict[str, Any]:
    """Run historical, goldset, activity, and cache checks through workflow.py."""
    batch, mapping, source_sha = _write_history_inputs(ctx)
    history_request = ctx.request("historical-import", batch_path=str(batch), mapping_path=str(mapping),
        source_sha256=source_sha, input_kind="synthetic", evidence_kind="test_only", allow_controlled_test=True)
    _, history_response = ctx.phase("historical-import", [{"node_id": "historical-import", "command_kind": "historical_import",
        "depends_on": [], "request": history_request, "input_refs": []}])
    history_stage = ctx.output(history_response, "historical-import").parent
    goldset = _run_goldset(ctx, core)
    activity_path, activity_report = _run_activity(ctx)
    cache_path, cache = _run_cache_inspect(ctx)
    return {"historical_import_stage": history_stage, "historical_response": history_response,
            "goldset": goldset, "activity_report_path": activity_path, "activity_report": activity_report,
            "cache_evidence_path": cache_path, "cache": cache,
            "review_root": review.get("review_root")}
