"""Synthetic end-to-end fixtures for the evaluation-only pending-review chain."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys

from tests.test_source_advance_cli import SourceAdvanceCliTests

ROOT = Path(__file__).resolve().parents[1]


def canonical_json(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _run(script: str, *args: str) -> None:
    result = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / script), *args],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False)
    if result.returncode:
        raise AssertionError(f"{script} failed ({result.returncode}): {result.stdout}{result.stderr}")


def _trace(root: Path, task: dict, result_value: dict, suffix: str) -> dict:
    digest = hashlib.sha256(canonical_json(result_value)).hexdigest()
    raw = {"task_ref": f"codex-agent:eval-fixture-{suffix}", "turn_or_call_id": f"eval-fixture-{suffix}",
        "model": task["expected_producer"]["model"], "effort": task["expected_producer"]["effort"],
        "task_id": task["task_id"], "task_kind": task["task_kind"],
        "request_sha256": task["request_sha256"], "result_content_sha256": digest, "evidence_kind": "test_only"}
    raw_path = root / f"{suffix}-raw.json"
    raw_path.write_bytes(canonical_json(raw))
    trace = {"schema_version": "1.0", "capture_method": "codex_subagent_tool", **raw,
        "captured_at": "2026-11-09T00:00:00Z", "raw_record": {"path": str(raw_path),
        "sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest()}}
    trace_path = root / f"{suffix}-trace.json"
    trace_path.write_bytes(canonical_json(trace))
    return {"schema_version": "1.0", "task_id": task["task_id"], "task_kind": task["task_kind"],
        "request_sha256": task["request_sha256"], "input_sha256": task["input_sha256"],
        "producer": {"execution_kind": "controlled_test", "model": task["expected_producer"]["model"],
            "effort": task["expected_producer"]["effort"], "task_ref": raw["task_ref"]},
        "result": result_value, "evidence_refs": [{"kind": "codex_task_trace", "path": str(trace_path),
            "sha256": hashlib.sha256(trace_path.read_bytes()).hexdigest()}]}


def prepare_evaluation_articles(root: Path, *, risk_tier: str = "safety_critical",
                                build_downstream: bool = True, second_page: bool = False) -> dict:
    """Build one traced synthetic pending requirements/translation/articles chain."""
    manifest, candidate_path, review_path, candidate = SourceAdvanceCliTests().prepare_pipeline(root, second_page=second_page)
    advance_dir, response = SourceAdvanceCliTests().advance(root, manifest, candidate_path, review_path,
        stage_id="eval-source-advance", allow_controlled_test=True)
    if response["status"] != "complete":
        raise AssertionError(f"source advance failed: {response}")
    block = candidate["blocks"][0]
    bid = block["block_id"]
    req_task_id = "eval-requirements-task"
    req_export = root / "eval-requirements-export.json"
    req_export.write_bytes(canonical_json({"schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": "eval-requirements-export", "source_advance_manifest_path": str(advance_dir / "stage-manifest.json"),
        "candidate_stage_manifest_path": str(candidate_path), "block_ids": [bid], "task_id": req_task_id,
        "task_kind": "requirements", "source_mode": "pending_review",
        "expected_producer": {"model": "gpt-6.1-sol", "effort": "high", "role": "extractor"},
        "allow_controlled_test": True}))
    _run("requirements_draft.py", "export", "--request", str(req_export))
    req_export_dir = manifest.parent / "workflow-stages" / "eval-requirements-export"
    req_task = json.loads((req_export_dir / "task.json").read_text(encoding="utf-8"))
    text = block["original_text"]
    end = min(len(text), max(1, len(text.split()[0])))
    span = {"block_id": bid, "start": 0, "end": end, "quote": text[:end]}
    requirement = {"block_id": bid, "source_spans": [span], "summary": "Synthetic typed evaluation requirement",
        "requirement_level": "mandatory", "applicability": "applicable", "fields": [{"name": "criterion", "source_spans": [span]}],
        "conditions": [], "exceptions": [], "risk_tier": risk_tier, "rationale": "Explicit test fixture classification",
        "topic_id": "fixture-topic", "test_item_ids": ["fixture-test-item"]}
    req_result = _trace(root, req_task, {"requirements": [requirement]}, "eval-requirements")
    req_result_path = root / "eval-requirements-result.json"
    req_result_path.write_bytes(canonical_json(req_result))
    req_import = root / "eval-requirements-import.json"
    req_import.write_bytes(canonical_json({"schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": "eval-requirements-import", "task_stage_manifest_path": str(req_export_dir / "stage-manifest.json"),
        "result_path": str(req_result_path), "attempt_id": "eval-requirements-attempt", "allow_controlled_test": True}))
    _run("requirements_draft.py", "import", "--request", str(req_import))
    req_stage = manifest.parent / "workflow-stages" / "eval-requirements-import" / "stage-manifest.json"
    result = {"manifest": manifest, "candidate_stage_manifest_path": candidate_path,
        "source_advance_stage_manifest_path": advance_dir / "stage-manifest.json", "requirements_stage_manifest_path": req_stage,
        "block": block, "requirements_task": req_task}
    if not build_downstream:
        return result

    translation_request = root / "eval-translation-export.json"
    translation_request.write_bytes(canonical_json({"schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": "eval-translation-export", "source_advance_manifest_path": str(advance_dir / "stage-manifest.json"),
        "candidate_stage_manifest_path": str(candidate_path), "block_ids": [bid], "task_id": "eval-translation-task",
        "context_block_ids": [], "task_kind": "translation", "evaluation_only": True,
        "requirements_stage_manifest_path": str(req_stage),
        "expected_producer": {"model": "gpt-6.1-sol", "effort": "high", "role": "translator"}, "allow_controlled_test": True}))
    _run("workflow_task.py", "export", "--request", str(translation_request))
    translation_task_dir = manifest.parent / "workflow-stages" / "eval-translation-export"
    translation_task = json.loads((translation_task_dir / "task.json").read_text(encoding="utf-8"))
    translated = {"block_id": bid, "translation": "合成评测译文"}
    translation_result = _trace(root, translation_task, translated, "eval-translation")
    translation_result_path = root / "eval-translation-result.json"
    translation_result_path.write_bytes(canonical_json(translation_result))
    translation_import = root / "eval-translation-import.json"
    translation_import.write_bytes(canonical_json({"schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": "eval-translation-import", "task_stage_manifest_path": str(translation_task_dir / "stage-manifest.json"),
        "result_path": str(translation_result_path), "attempt_id": "eval-translation-attempt", "allow_controlled_test": True}))
    _run("workflow_task.py", "import", "--request", str(translation_import))
    translation_stage = manifest.parent / "workflow-stages" / "eval-translation-import" / "stage-manifest.json"

    articles_request = root / "eval-articles-build.json"
    articles_request.write_bytes(canonical_json({"schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": "eval-articles", "candidate_stage_manifest_path": str(candidate_path),
        "source_advance_manifest_path": str(advance_dir / "stage-manifest.json"),
        "translation_stage_manifest_paths": [str(translation_stage)], "expected_block_ids": [bid],
        "evaluation_only": True, "requirements_stage_manifest_path": str(req_stage), "allow_controlled_test": True}))
    _run("draft_articles.py", "build", "--request", str(articles_request))
    articles_stage = manifest.parent / "workflow-stages" / "eval-articles" / "stage-manifest.json"
    semantic_export = root / "eval-semantic-export.json"
    semantic_export.write_bytes(canonical_json({"schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": "eval-semantic-export", "articles_stage_manifest_path": str(articles_stage),
        "block_ids": [bid], "context_block_ids": [], "task_id": "eval-semantic-task",
        "expected_producer": {"model": "gpt-6.1-sol", "effort": "high", "role": "reviewer"},
        "allow_controlled_test": True}))
    _run("semantic_review.py", "export", "--request", str(semantic_export))
    semantic_task_dir = manifest.parent / "workflow-stages" / "eval-semantic-export"
    semantic_task = json.loads((semantic_task_dir / "task.json").read_text(encoding="utf-8"))
    semantic_result = _trace(root, semantic_task,
        {"blocks": [{"block_id": bid, "status": "checked", "findings": []}]}, "eval-semantic")
    semantic_result_path = root / "eval-semantic-result.json"
    semantic_result_path.write_bytes(canonical_json(semantic_result))
    semantic_import = root / "eval-semantic-import.json"
    semantic_import.write_bytes(canonical_json({"schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": "eval-semantic-import", "task_stage_manifest_path": str(semantic_task_dir / "stage-manifest.json"),
        "result_path": str(semantic_result_path), "attempt_id": "eval-semantic-attempt", "allow_controlled_test": True}))
    _run("semantic_review.py", "import", "--request", str(semantic_import))
    semantic_stage = manifest.parent / "workflow-stages" / "eval-semantic-import" / "stage-manifest.json"
    return {"manifest": manifest, "candidate_stage_manifest_path": candidate_path,
        "source_advance_stage_manifest_path": advance_dir / "stage-manifest.json", "requirements_stage_manifest_path": req_stage,
        "translation_stage_manifest_path": translation_stage, "articles_stage_manifest_path": articles_stage,
        "semantic_stage_manifest_path": semantic_stage,
        "semantic_task_stage_manifest_path": semantic_task_dir / "stage-manifest.json", "block": block,
        "requirements_task": req_task, "translation_task": translation_task, "semantic_task": semantic_task}
