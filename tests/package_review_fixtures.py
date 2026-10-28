"""Synthetic, public-CLI fixtures for package-level review acceptance tests.

The helpers in this module deliberately return committed stage paths so callers
can inspect the same file seams that a package-review consumer reads.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def _run_cli(script: str, command: str, request_path: Path) -> dict:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "scripts"), env.get("PYTHONPATH", "")])
    completed = subprocess.run(
        [sys.executable, "-X", "utf8", str(ROOT / "scripts" / script), command,
         "--request", str(request_path)],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", env=env,
    )
    if completed.returncode != 0:
        try:
            result = json.loads(completed.stdout)
        except (json.JSONDecodeError, TypeError):
            result = {}
        summary = {key: result[key] for key in ("status", "code") if key in result}
        raise RuntimeError(f"{script} {command} failed ({completed.returncode}): {summary}")
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{script} {command} returned invalid JSON") from exc


def build_package_review_bundle(root: Path, *, suffix: str = "package-review") -> dict[str, Path]:
    """Create a complete synthetic/test_only review bundle through public CLIs.

    Returned paths include the registered job manifest, final bundle stage,
    policy, one-time review root, and semantic/reference stages. Model output is
    controlled test data bound to an actual exported task and imported by CLI.
    """
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)

    # Import modules, rather than unittest classes as tests, to prevent test
    # discovery from treating these fixture calls as new test instances.
    audit_module = importlib.import_module("tests.test_audit_bundle_cli")
    audit_helper = audit_module.AuditBundleCliTests()
    review_root = root / "review-vault"
    review_root.mkdir(exist_ok=True)
    # Inject the review root before registration, then build English source,
    # complete controlled translations, and articles through public CLIs.
    # Explicit applicability avoids the fixture's default unknown value; the
    # engineering tier remains for downstream professional authorization.
    job_module = importlib.import_module("tests.test_job_preflight_cli")
    job_fixture = job_module.JobPreflightCliTests
    original_prepare = job_fixture.prepare

    def prepare_with_review_root(instance, fixture_root: Path, job_id: str = "JOB-001"):
        source, jobs, request, pdf_bytes = original_prepare(instance, fixture_root, job_id)
        request_doc = json.loads(request.read_text(encoding="utf-8"))
        policy_path = Path(request_doc["policy_path"])
        policy_doc = json.loads(policy_path.read_text(encoding="utf-8"))
        policy_doc["review_vault_roots"] = [str(review_root)]
        policy_path.write_text(json.dumps(policy_doc), encoding="utf-8")
        return source, jobs, request, pdf_bytes

    from tests.workflow_fixtures import import_controlled_translation, prepare_ready_source

    with patch.object(job_fixture, "prepare", prepare_with_review_root):
        manifest, candidate_stage, advance_stage, candidate_doc = prepare_ready_source(
            root, source_lang="en", source_pages=[["Pressure shall be 5 bar."]],
        )
    translations = [import_controlled_translation(
        root, manifest, candidate_stage, advance_stage, block, "压力必须为 5 bar。",
        suffix=f"{suffix}-{index}",
    ) for index, block in enumerate(candidate_doc["blocks"])]
    articles_request = root / f"{suffix}-translated-articles.json"
    articles_request.write_text(json.dumps({
        "schema_version": "1.0", "manifest_path": str(manifest), "stage_id": f"{suffix}-articles",
        "candidate_stage_manifest_path": str(candidate_stage),
        "source_advance_manifest_path": str(advance_stage),
        "translation_stage_manifest_paths": [str(path) for path in translations],
        "expected_block_ids": [block["block_id"] for block in candidate_doc["blocks"]],
        "allow_controlled_test": True,
    }), encoding="utf-8")
    _run_cli("draft_articles.py", "build", articles_request)
    articles = manifest.parent / "workflow-stages" / f"{suffix}-articles" / "stage-manifest.json"
    requirements_source_review = manifest.parent / "source-stages" / "review-001" / "stage-manifest.json"
    requirements_source_advance = manifest.parent / "source-stages" / "advance-001" / "stage-manifest.json"
    manifest, articles, requirements, sampling = audit_helper.prepare_bundle_inputs(
        root, suffix=f"-{suffix}",
        source_inputs=(manifest, candidate_stage, requirements_source_review, articles),
        source_advance_path=requirements_source_advance, applicability_value="applicable",
    )
    manifest_doc = json.loads(manifest.read_text(encoding="utf-8"))
    policy_path = Path(manifest_doc["policy_path"])

    article_doc = json.loads(articles.read_text(encoding="utf-8"))
    article_inputs = {item["role"]: Path(item["path"]) for item in article_doc["inputs"]}
    candidate_stage = article_inputs["candidate_stage_manifest"]
    candidate_doc = json.loads((candidate_stage.parent / "candidates.json").read_text(encoding="utf-8"))
    block_ids = [item["block_id"] for item in candidate_doc["blocks"]]

    # Exercise semantic export/import with complete checked coverage and no
    # findings. The result remains controlled_test; it represents no human or
    # external model review.
    task_id = f"{suffix}-semantic-task"
    semantic_export = root / f"{suffix}-semantic-export.json"
    semantic_export.write_text(json.dumps({
        "schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": f"{suffix}-semantic-export", "articles_stage_manifest_path": str(articles),
        "block_ids": block_ids, "context_block_ids": [], "task_id": task_id,
        "expected_producer": {"model": "fixture-model", "effort": "medium", "role": "reviewer"},
        "allow_controlled_test": True,
    }), encoding="utf-8")
    _run_cli("semantic_review.py", "export", semantic_export)
    semantic_task_stage = manifest.parent / "workflow-stages" / f"{suffix}-semantic-export"
    task = json.loads((semantic_task_stage / "task.json").read_text(encoding="utf-8"))
    result_body = {"blocks": [
        {"block_id": block_id, "status": "checked", "findings": []} for block_id in task["block_ids"]
    ]}

    from job_contract import canonical_json

    task_ref = f"codex-agent:{suffix}-controlled-fixture"
    trace_base = {
        "task_ref": task_ref, "turn_or_call_id": f"{suffix}-semantic-call",
        "model": "fixture-model", "effort": "medium", "task_id": task["task_id"],
        "task_kind": "semantic_review", "request_sha256": task["request_sha256"],
        "result_content_sha256": hashlib.sha256(canonical_json(result_body)).hexdigest(),
        "evidence_kind": "test_only",
    }
    raw_path = root / f"{suffix}-semantic-raw.json"
    raw_path.write_bytes(canonical_json(trace_base))
    trace = {
        "schema_version": "1.0", "capture_method": "codex_subagent_tool", **trace_base,
        "captured_at": "2026-10-28T00:00:00Z",
        "raw_record": {"path": str(raw_path), "sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest()},
    }
    trace_path = root / f"{suffix}-semantic-trace.json"
    trace_path.write_bytes(canonical_json(trace))
    semantic_result = {
        "schema_version": "1.0", "task_id": task["task_id"], "task_kind": "semantic_review",
        "request_sha256": task["request_sha256"], "input_sha256": task["input_sha256"],
        "producer": {"execution_kind": "controlled_test", "model": "fixture-model",
                     "effort": "medium", "task_ref": task_ref},
        "result": result_body,
        "evidence_refs": [{"kind": "codex_task_trace", "path": str(trace_path),
                            "sha256": hashlib.sha256(trace_path.read_bytes()).hexdigest()}],
    }
    result_path = root / f"{suffix}-semantic-result.json"
    result_path.write_bytes(canonical_json(semantic_result))
    semantic_import = root / f"{suffix}-semantic-import.json"
    semantic_import.write_text(json.dumps({
        "schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": f"{suffix}-semantic-import",
        "task_stage_manifest_path": str(semantic_task_stage / "stage-manifest.json"),
        "result_path": str(result_path), "attempt_id": f"{suffix}-semantic-attempt",
        "allow_controlled_test": True,
    }), encoding="utf-8")
    _run_cli("semantic_review.py", "import", semantic_import)
    semantic_stage = manifest.parent / "workflow-stages" / f"{suffix}-semantic-import" / "stage-manifest.json"

    # An empty catalog is valid: this fixture's source and requirement contain
    # no reference citation to assess. The checker still runs and commits its
    # report, proving reference verification executed.
    catalog = root / f"{suffix}-reference-catalog.json"
    catalog.write_text(json.dumps({"schema_version": "1.0", "references": []}), encoding="utf-8")
    source_review = manifest.parent / "source-stages" / "review-sampling" / "stage-manifest.json"
    reference_request = root / f"{suffix}-reference-check.json"
    reference_request.write_text(json.dumps({
        "schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": f"{suffix}-reference-check",
        "source_review_stage_manifest_path": str(source_review),
        "requirements_stage_manifest_path": str(requirements),
        "reference_catalog_path": str(catalog), "allow_controlled_test": True,
    }), encoding="utf-8")
    _run_cli("reference_check.py", "check", reference_request)
    reference_stage = manifest.parent / "workflow-stages" / f"{suffix}-reference-check" / "stage-manifest.json"

    bundle_request = root / f"{suffix}-bundle-render.json"
    bundle_stage_id = f"{suffix}-complete-bundle"
    bundle_request.write_text(json.dumps({
        "schema_version": "1.0", "manifest_path": str(manifest), "stage_id": bundle_stage_id,
        "articles_stage_manifest_path": str(articles),
        "requirements_stage_manifest_paths": [str(requirements)],
        "sampling_stage_manifest_path": str(sampling),
        "semantic_stage_manifest_paths": [str(semantic_stage)],
        "reference_stage_manifest_paths": [str(reference_stage)],
        "allow_controlled_test": True,
    }), encoding="utf-8")
    _run_cli("audit_bundle.py", "render", bundle_request)
    bundle_stage = manifest.parent / "workflow-stages" / bundle_stage_id / "stage-manifest.json"

    return {
        "manifest": manifest,
        "bundle_stage": bundle_stage,
        "bundle_root": bundle_stage.parent,
        "policy": policy_path,
        "review_root": review_root,
        "articles_stage": articles,
        "requirements_stage": requirements,
        "sampling_stage": sampling,
        "semantic_stage": semantic_stage,
        "reference_stage": reference_stage,
    }
