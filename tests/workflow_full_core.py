"""Core builders for the retained, test-only two-source workflow harness."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tests.workflow_full_driver import Scenario, digest, node, ref
from tests.workflow_full_model import write_model_result


def _stage(ctx: Scenario, response: dict[str, Any], node_id: str) -> Path:
    return ctx.output(response, node_id)


def _fixed_ocr_backend(ctx: Scenario) -> Path:
    """Create only test-owned renderer/worker/config files; workflow runs the fixed OCR adapter."""
    from tests.test_source_ocr_cli import PNG_1X1

    renderer = ctx.store_bytes("foreign-ocr-renderer.py", (
        "import argparse\nfrom pathlib import Path\n"
        "p=argparse.ArgumentParser(); p.add_argument('--pdf',required=True); "
        "p.add_argument('--output-dir',required=True); p.add_argument('--dpi',type=int,required=True); "
        "p.add_argument('--expected-pages',type=int,required=True); a=p.parse_args()\n"
        f"png={PNG_1X1!r}\n"
        "out=Path(a.output_dir); out.mkdir(parents=True,exist_ok=True)\n"
        "[(out/f'page-{i:02d}.png').write_bytes(png) for i in range(1,a.expected_pages+1)]\n"
    ).encode("utf-8"))
    worker = ctx.store_bytes("foreign-ocr-worker.py", (
        "import json,sys\nrequest=json.load(sys.stdin)\n"
        "result=[{'text':'1 Scope. If oxygen is present, pressure shall not exceed 5 bar. Materials shall resist oxygen ignition.',"
        "'confidence':0.97,'bbox':[[0,0],[1,0],[1,1],[0,1]]}] if request['page']==1 else []\n"
        "print(json.dumps({'schema_version':'1.0','component':'controlled-test-worker',"
        "'component_version':'1','page':request['page'],'status':'ok' if result else 'empty','result':result}))\n"
    ).encode("utf-8"))
    config = {"schema_version": "1.0", "backend_kind": "controlled_test",
        "python_executable": __import__("sys").executable,
        "renderer_executable": __import__("sys").executable,
        "renderer_arguments": [str(renderer)],
        "worker_command": [__import__("sys").executable, str(worker)], "models": {}}
    return ctx.store("foreign-ocr-backend-config.json", config)


def _inventory_and_risk(ctx: Scenario, candidate_manifest: Path) -> tuple[Path, Path, dict[str, Any]]:
    from tests.test_source_review_cli import SourceReviewCliTests

    candidate = json.loads((candidate_manifest.parent / "candidates.json").read_text(encoding="utf-8"))
    helper = SourceReviewCliTests()
    inventory = helper.make_inventory(candidate["source"]["sha256"], candidate, omit_annex=True)
    observed = json.loads((candidate_manifest.parent / "inventory.json").read_text(encoding="utf-8"))
    for domain, record in observed["domains"].items():
        candidate_items = [item for item in record["items"] if item.get("status") == "candidate"]
        inventory["domains"][domain] = ({"status": "candidate", "items": candidate_items}
            if candidate_items else {"status": "empty", "items": []})
    risk = {"schema_version": "1.0", "source_sha256": candidate["source"]["sha256"],
        "blocks": [{"block_id": block["block_id"], "risk_tier": "ordinary",
                    "rationale": "Synthetic fixture classification for workflow integration only."}
                   for block in candidate["blocks"]]}
    return ctx.store("expected-inventory.json", inventory), ctx.store("source-risk-map.json", risk), candidate


def _register_and_extract(ctx: Scenario) -> tuple[Path, Path, Path | None, Path, dict[str, Any]]:
    registration = {"schema_version": "1.0", "job_id": ctx.job_id,
        "standard_id": "SYNTHETIC-EN-STD" if ctx.lang == "en" else "SYNTHETIC-ZH-STD",
        "edition": "2026-test", "source_pdf": str(ctx.source_pdf),
        "job_root": str(ctx.job_root), "policy_path": str(ctx.policy_path)}
    nodes = [node("register", "register_pdf", registration)]
    nodes.append(node("text", "source_text", {"schema_version": "1.0", "stage_id": ctx.stage("source-text"),
        "source_lang": ctx.lang, "input_kind": "synthetic"}, depends=("register",),
        refs=(ref("manifest_path", "register", "manifest.json"),)))
    if ctx.lang == "en":
        config_path = _fixed_ocr_backend(ctx)
        nodes.append(node("ocr", "source_ocr", {"schema_version": "1.0", "stage_id": ctx.stage("source-ocr"),
            "source_lang": "en", "backend_config_path": str(config_path), "input_kind": "synthetic"},
            depends=("register",), refs=(ref("manifest_path", "register", "manifest.json"),)))
    _, response = ctx.phase("register-and-extract", nodes)
    text_stage = _stage(ctx, response, "text")
    ocr_stage = _stage(ctx, response, "ocr") if ctx.lang == "en" else None
    if digest(ctx.source_pdf) != ctx.source_sha256:
        raise AssertionError("The original synthetic PDF bytes changed during registration/extraction.")
    candidate_stage = ocr_stage if ocr_stage is not None else text_stage
    candidate = json.loads((candidate_stage.parent / "candidates.json").read_text(encoding="utf-8"))
    return ctx.manifest_path, text_stage, ocr_stage, candidate_stage, candidate


def _review_and_advance(ctx: Scenario, candidate_stage: Path, *, advance_name: str) -> tuple[Path, Path]:
    expected_path, risk_path, _ = _inventory_and_risk(ctx, candidate_stage)
    review_request = ctx.request("source-review", candidate_stage_manifest_path=str(candidate_stage),
        expected_inventory_path=str(expected_path), risk_map_path=str(risk_path))
    _, reviewed = ctx.phase("source-review", [node("review", "source_review", review_request)])
    review_stage = _stage(ctx, reviewed, "review")
    advance_request = ctx.request(advance_name, candidate_stage_manifest_path=str(candidate_stage),
        review_stage_manifest_path=str(review_stage), allow_controlled_test=True)
    _, advanced = ctx.phase(advance_name, [node("advance", "source_advance", advance_request)])
    return review_stage, _stage(ctx, advanced, "advance")


def _source_sampling(ctx: Scenario, candidate_stage: Path, review_stage: Path,
                     *, name: str, requirements: list[Path] | None = None) -> Path:
    request = ctx.request(name, stage_kind="source", seed=f"{ctx.label}-fixed-seed",
        candidate_stage_manifest_path=str(candidate_stage), source_review_stage_manifest_path=str(review_stage),
        allow_controlled_test=True)
    if requirements:
        request["requirements_stage_manifest_paths"] = [str(path) for path in requirements]
    _, response = ctx.phase(name, [node("sample", "sampling_plan", request)])
    return _stage(ctx, response, "sample")


def _pause_recheck_resume(ctx: Scenario, candidate_stage: Path, review_stage: Path,
                          sampling_stage: Path) -> dict[str, Path]:
    sample_dir = sampling_stage.parent
    sampling_plan = json.loads((sample_dir / "sampling-plan.json").read_text(encoding="utf-8"))
    candidate = json.loads((candidate_stage.parent / "candidates.json").read_text(encoding="utf-8"))
    candidate_record = json.loads(candidate_stage.read_text(encoding="utf-8"))
    evidence = ctx.store_bytes("quality-pause-evidence.txt", b"Synthetic controlled quality event; test-only fixture evidence.\n")
    record_request = {"schema_version": "1.0", "manifest_path": str(ctx.manifest_path),
        "event_id": ctx.stage("quality-pause-event"),
        "stage_kind": "source", "phase_revision": candidate_record["manifest_sha256"],
        "population_sha256": sampling_plan["population_sha256"],
        "sampling_plan_sha256": digest(sample_dir / "sampling-plan.json"),
        "sampling_stage_manifest_path": str(sampling_stage), "target_stage_manifest_path": str(candidate_stage),
        "item_id": sampling_plan["union_ids"][0], "defect_type": "unknown",
        "evidence": {"path": str(evidence), "sha256": digest(evidence)}, "actor": "synthetic-test-actor",
        "occurred_at": "2026-10-23T00:00:00Z", "evidence_kind": "test_only"}
    status_request = {"schema_version": "1.0", "manifest_path": str(ctx.manifest_path), "stage_kind": "source"}
    _, paused = ctx.phase("quality-pause", [
        node("record", "quality_record", record_request),
        node("status", "quality_status", status_request, depends=("record",),
             refs=(ref("manifest_path", "record", "manifest.json"),)),
    ], cache_mode="off")
    status_doc = json.loads(ctx.output(paused, "status", "response.json").read_text(encoding="utf-8"))
    if not status_doc.get("paused") or not status_doc.get("pause_event_ids"):
        raise AssertionError("Synthetic source quality event did not create its expected isolated pause.")

    model_result_path = ctx.assets_dir / "quality-recheck-model-result.json"
    export_request = ctx.request("quality-recheck-export", stage_kind="source",
        pause_event_ids=status_doc["pause_event_ids"],
        revision_candidate_path=status_doc["events"][0]["target_stage_manifest_path"],
        model_task_id=ctx.stage("quality-review-task"),
        expected_model_producer={"model": "fixture-model", "effort": "medium", "role": "quality_reviewer"},
        allow_controlled_test=True)
    import_request = ctx.request("quality-recheck-import", stage_kind="source",
        pause_event_ids=status_doc["pause_event_ids"],
        revision_candidate_path=status_doc["events"][0]["target_stage_manifest_path"],
        model_result_path=str(model_result_path), allow_controlled_test=True)
    recheck_request, waiting = ctx.phase("quality-recheck", [
        node("export", "quality_recheck", export_request),
        node("import", "quality_recheck", import_request, depends=("export",),
             refs=(ref("model_task_stage_manifest_path", "export"),)),
    ], expected_exit=2, expected_status="waiting_model")
    task_path = ctx.output(waiting, "export", "recheck-model-task.json")
    task_doc = json.loads(task_path.read_text(encoding="utf-8"))
    result_body = {"items": [{"item_id": item["item_id"], "checks": [
        {"category": category, "status": "checked", "findings": []}
        for category in task_doc["context"]["check_categories"]]}
        for item in task_doc["context"]["items"]]}
    result_file = write_model_result(ctx, task_doc, result_body, "quality-recheck")
    if result_file != model_result_path:
        model_result_path.write_bytes(result_file.read_bytes())
    rechecked = ctx.invoke("resume", recheck_request, expected_exit=2, expected_status="waiting_human")
    import_stage = _stage(ctx, rechecked, "import")
    report_path = import_stage.parent / "recheck-report.json"
    review_path = import_stage.parent / "required-human-review.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    required_review = json.loads(review_path.read_text(encoding="utf-8"))
    accepted = report["accepted_revision"]
    accepted_for_resume = {key: accepted[key] for key in
        ("kind", "manifest_path", "manifest_sha256", "candidates_sha256", "content_sha256")}
    evidence = ctx.store_bytes("quality-human-review-evidence.txt",
        b"Synthetic controlled review evidence; no actual human review was performed.\n")
    revision_hashes = {item["item_id"]: item["sha256"] for item in accepted["item_content_sha256"]}
    reviewer_events = [{"item_id": row["item_id"], "review_categories": row["required_categories"],
        "verdict": "accepted", "reviewer": "synthetic-test-reviewer", "reviewed_at": "2026-10-23T00:02:00Z",
        "evidence": {"path": str(evidence), "sha256": digest(evidence)}, "evidence_kind": "test_only",
        "revision_content_sha256": revision_hashes[row["item_id"]], "recheck_report_sha256": digest(report_path)}
        for row in required_review["required_categories_by_item"]]
    reviewer_path = ctx.store("quality-reviewer-events.json", reviewer_events)
    resolution_request = ctx.request("quality-resolution", stage_kind="source",
        recheck_stage_manifest_path=str(import_stage), pause_event_refs=report["pause_event_refs"],
        accepted_revision=accepted_for_resume, reviewer_events_path=str(reviewer_path), allow_controlled_test=True)
    resolution_request_path, resolution = ctx.phase("quality-resume", [node("resolve", "quality_resume", resolution_request)])
    resolution_stage = ctx.output(resolution, "resolve", "event.json")
    if not resolution_stage.is_file():
        raise AssertionError("Quality resume did not preserve its committed resolution event.")
    ctx.invoke("status", recheck_request, expected_exit=0, expected_status="complete")
    ctx.invoke("resume", recheck_request, expected_exit=0, expected_status="complete")
    if digest(ctx.source_pdf) != ctx.source_sha256:
        raise AssertionError("The original synthetic PDF changed during controlled quality recovery.")
    return {"quality_sampling_stage": sampling_stage, "quality_record_event": resolution_stage,
        "quality_recheck_stage": import_stage, "quality_resume_request": resolution_request_path}


def _controlled_translations(ctx: Scenario, candidate_stage: Path, advance_stage: Path,
                             candidate: dict[str, Any]) -> list[Path]:
    ids = [block["block_id"] for block in candidate["blocks"]]
    nodes: list[dict[str, Any]] = []
    exports: dict[str, dict[str, Any]] = {}
    result_paths: dict[str, Path] = {}
    for index, block_id in enumerate(ids, 1):
        suffix = f"{index:02d}"
        export_id, import_id = f"export-{suffix}", f"import-{suffix}"
        export_request = ctx.request(f"translation-export-{suffix}",
            source_advance_manifest_path=str(advance_stage), candidate_stage_manifest_path=str(candidate_stage),
            block_ids=[block_id], task_id=ctx.stage(f"translation-task-{suffix}"), context_block_ids=[],
            task_kind="translation", expected_producer={"model": "fixture-model", "effort": "medium", "role": "translator"},
            allow_controlled_test=True)
        result_path = ctx.assets_dir / f"translation-result-{suffix}.json"
        import_request = ctx.request(f"translation-import-{suffix}", task_stage_manifest_path=str(candidate_stage),
            result_path=str(result_path), attempt_id=ctx.stage(f"translation-attempt-{suffix}"), allow_controlled_test=True)
        nodes.append(node(export_id, "translation_export", export_request))
        nodes.append(node(import_id, "translation_import", import_request, depends=(export_id,),
            refs=(ref("task_stage_manifest_path", export_id),)))
        exports[export_id] = {"block_id": block_id, "import_id": import_id}
        result_paths[export_id] = result_path
    request_path, waiting = ctx.phase("translations", nodes, expected_exit=2, expected_status="waiting_model")
    for export_id, info in exports.items():
        task = json.loads(ctx.output(waiting, export_id, "task.json").read_text(encoding="utf-8"))
        source_text = task["blocks"][0]["original_text"]
        phrase_translations = (
            ("1 Scope", "1 范围"),
            ("If oxygen is present, pressure shall not exceed 5 bar.", "氧气存在时，压力不得超过 5 bar。"),
            ("Materials shall resist oxygen ignition.", "材料应耐受氧气引燃。"),
        )
        translation = source_text
        for source_phrase, translated_phrase in phrase_translations:
            translation = translation.replace(source_phrase, translated_phrase)
        if (translation == source_text or "5 bar" not in translation
                or "If oxygen is present, pressure shall not exceed 5 bar." in translation
                or "Materials shall resist oxygen ignition." in translation):
            raise AssertionError("The controlled English fixture did not map its known phrases and preserve '5 bar'.")
        result = {"block_id": info["block_id"], "translation": translation}
        written = write_model_result(ctx, task, result, f"translation-{list(exports).index(export_id) + 1:02d}")
        result_paths[export_id].write_bytes(written.read_bytes())
    completed = ctx.invoke("resume", request_path)
    return [_stage(ctx, completed, info["import_id"]) for info in exports.values()]


def _requirements(ctx: Scenario, candidate_stage: Path, advance_stage: Path,
                  candidate: dict[str, Any]) -> Path:
    blocks = candidate["blocks"]
    export_request = ctx.request("requirements-export", source_advance_manifest_path=str(advance_stage),
        candidate_stage_manifest_path=str(candidate_stage), block_ids=[block["block_id"] for block in blocks],
        task_id=ctx.stage("requirements-task"), task_kind="requirements", source_mode="ready",
        expected_producer={"model": "fixture-model", "effort": "medium", "role": "extractor"},
        allow_controlled_test=True)
    result_path = ctx.assets_dir / "requirements-model-result.json"
    import_request = ctx.request("requirements-import", task_stage_manifest_path=str(candidate_stage),
        result_path=str(result_path), attempt_id=ctx.stage("requirements-attempt"), allow_controlled_test=True)
    phase_request, waiting = ctx.phase("requirements", [
        node("export", "requirements_export", export_request),
        node("import", "requirements_import", import_request, depends=("export",),
             refs=(ref("task_stage_manifest_path", "export"),)),
    ], expected_exit=2, expected_status="waiting_model")
    task = json.loads(ctx.output(waiting, "export", "task.json").read_text(encoding="utf-8"))
    rows = []
    def exact_span(block: dict[str, Any], quote: str) -> dict[str, Any]:
        text = block["original_text"]
        start = text.find(quote)
        if start < 0 or text.find(quote, start + 1) >= 0:
            raise AssertionError(f"Expected one exact source occurrence for synthetic requirement span: {quote!r}")
        return {"block_id": block["block_id"], "start": start, "end": start + len(quote), "quote": quote}

    for index, block in enumerate(task["blocks"], 1):
        text = block["original_text"]
        if ctx.lang == "zh":
            pressure = "氧气存在时，压力不得超过5 bar。"
            condition = "氧气存在时"
            materials = "材料应耐氧燃烧。"
            material_property = "耐氧燃烧"
            pressure_summary = "氧气存在时，压力不得超过5 bar。"
            materials_summary = "材料应耐氧燃烧。"
        else:
            pressure = "If oxygen is present, pressure shall not exceed 5 bar."
            condition = "If oxygen is present"
            materials = "Materials shall resist oxygen ignition."
            material_property = "resist oxygen ignition"
            pressure_summary = "When oxygen is present, pressure shall not exceed 5 bar."
            materials_summary = "Materials shall resist oxygen ignition."
        if pressure in text:
            clause_span = exact_span(block, pressure)
            condition_span = exact_span(block, condition)
            five_span = exact_span(block, "5")
            bar_span = exact_span(block, "bar")
            rows.append({"block_id": block["block_id"], "source_spans": [clause_span],
                "summary": pressure_summary,
                "requirement_level": "mandatory", "applicability": "conditional",
                "fields": [{"name": "maximum_pressure", "value": "5", "source_spans": [five_span]},
                           {"name": "pressure_unit", "value": "bar", "source_spans": [bar_span]}],
                "conditions": [{"text": condition, "source_spans": [condition_span]}], "exceptions": [],
                "risk_tier": "ordinary", "rationale": "Synthetic controlled fixture; applicability follows the explicit oxygen condition.",
                "topic_id": "synthetic-standard-requirements", "test_item_ids": ["synthetic-test-pressure-limit"]})
        if materials in text:
            clause_span = exact_span(block, materials)
            property_span = exact_span(block, material_property)
            rows.append({"block_id": block["block_id"], "source_spans": [clause_span],
                "summary": materials_summary,
                "requirement_level": "mandatory", "applicability": "applicable",
                "fields": [{"name": "ignition_resistance", "value": material_property,
                            "source_spans": [property_span]}],
                "conditions": [], "exceptions": [], "risk_tier": "ordinary",
                "rationale": "Synthetic controlled fixture; no standards conformance claim.",
                "topic_id": "synthetic-standard-requirements", "test_item_ids": ["synthetic-test-material-resistance"]})
    if not rows:
        raise AssertionError("The controlled OCR task did not expose the known source requirements.")
    result = write_model_result(ctx, task, {"requirements": rows}, "requirements")
    result_path.write_bytes(result.read_bytes())
    completed = ctx.invoke("resume", phase_request)
    return _stage(ctx, completed, "import")


def _articles(ctx: Scenario, candidate_stage: Path, advance_stage: Path,
              candidate: dict[str, Any], translations: list[Path]) -> Path:
    request = ctx.request("articles", candidate_stage_manifest_path=str(candidate_stage),
        source_advance_manifest_path=str(advance_stage), translation_stage_manifest_paths=[],
        expected_block_ids=[block["block_id"] for block in candidate["blocks"]], allow_controlled_test=True)
    # Translation stages are committed by a previous immutable workflow phase.
    request["translation_stage_manifest_paths"] = [str(path) for path in translations]
    nodes = [node("articles", "articles_build", request)]
    _, response = ctx.phase("articles", nodes)
    return _stage(ctx, response, "articles")


def _semantic(ctx: Scenario, candidate: dict[str, Any], articles_stage: Path) -> Path:
    block_ids = [block["block_id"] for block in candidate["blocks"]]
    export_request = ctx.request("semantic-export", articles_stage_manifest_path=str(articles_stage),
        block_ids=block_ids, context_block_ids=[], task_id=ctx.stage("semantic-task"),
        expected_producer={"model": "fixture-model", "effort": "medium", "role": "reviewer"},
        allow_controlled_test=True)
    result_path = ctx.assets_dir / "semantic-model-result.json"
    import_request = ctx.request("semantic-import", task_stage_manifest_path=str(articles_stage),
        result_path=str(result_path), attempt_id=ctx.stage("semantic-attempt"), allow_controlled_test=True)
    phase_request, waiting = ctx.phase("semantic", [
        node("export", "semantic_export", export_request),
        node("import", "semantic_import", import_request, depends=("export",),
             refs=(ref("task_stage_manifest_path", "export"),)),
    ], expected_exit=2, expected_status="waiting_model")
    task = json.loads(ctx.output(waiting, "export", "task.json").read_text(encoding="utf-8"))
    result_body = {"blocks": [{"block_id": block["block_id"], "status": "checked", "findings": []}
                              for block in task["blocks"]]}
    result = write_model_result(ctx, task, result_body, "semantic-review")
    result_path.write_bytes(result.read_bytes())
    completed = ctx.invoke("resume", phase_request)
    return _stage(ctx, completed, "import")


def _translation_sampling(ctx: Scenario, candidate_stage: Path, review_stage: Path,
                          articles_stage: Path, requirement_stage: Path,
                          semantic_stage: Path | None) -> Path:
    request = ctx.request("translation-sampling", stage_kind="translation",
        seed=f"{ctx.label}-translation-seed", candidate_stage_manifest_path=str(candidate_stage),
        source_review_stage_manifest_path=str(review_stage), articles_stage_manifest_path=str(articles_stage),
        requirements_stage_manifest_paths=[str(requirement_stage)], semantic_stage_manifest_paths=[],
        allow_controlled_test=True)
    if semantic_stage:
        request["semantic_stage_manifest_paths"] = [str(semantic_stage)]
    _, response = ctx.phase("translation-sampling", [node("sample", "sampling_plan", request)])
    return _stage(ctx, response, "sample")


def build_core(ctx: Scenario) -> dict[str, Any]:
    """Build one standard's candidate through current source/translation sampling via workflow CLI."""
    if digest(ctx.source_pdf) != ctx.source_sha256:
        raise AssertionError("The retained original PDF does not match its prepared SHA-256.")
    manifest, text_candidate_stage, ocr_stage, candidate_stage, candidate = _register_and_extract(ctx)
    review_stage, initial_advance = _review_and_advance(ctx, candidate_stage, advance_name="initial-advance")
    pause_artifacts: dict[str, Path] = {}
    if ctx.lang == "en":
        preliminary_sampling = _source_sampling(ctx, candidate_stage, review_stage, name="pre-pause-source-sampling")
        pause_artifacts = _pause_recheck_resume(ctx, candidate_stage, review_stage, preliminary_sampling)
        _, advance_stage = _review_and_advance(ctx, candidate_stage, advance_name="current-advance")
    else:
        advance_stage = initial_advance

    translations = _controlled_translations(ctx, candidate_stage, advance_stage, candidate) if ctx.lang == "en" else []
    requirements_stage = _requirements(ctx, candidate_stage, advance_stage, candidate)
    articles_stage = _articles(ctx, candidate_stage, advance_stage, candidate, translations)
    semantic_stage = _semantic(ctx, candidate, articles_stage) if ctx.lang == "en" else None
    source_sampling_stage = _source_sampling(ctx, candidate_stage, review_stage, name="current-source-sampling",
        requirements=[requirements_stage])
    translation_sampling_stage = (_translation_sampling(ctx, candidate_stage, review_stage, articles_stage,
        requirements_stage, semantic_stage) if ctx.lang == "en" else None)
    if digest(ctx.source_pdf) != ctx.source_sha256:
        raise AssertionError("The original PDF bytes changed during the workflow harness build.")
    artifacts: dict[str, Any] = {"candidate_stage": candidate_stage, "source_review_stage": review_stage,
        "advance_stage": advance_stage, "articles_stage": articles_stage,
        "requirements_stage": requirements_stage, "source_sampling_stage": source_sampling_stage,
        "translation_sampling_stage": translation_sampling_stage, "translation_stages": translations,
        "semantic_stage": semantic_stage, "ocr_candidate_stage": ocr_stage, **pause_artifacts}
    return {"candidate_stage": candidate_stage, "source_review_stage": review_stage,
        "advance_stage": advance_stage, "articles_stage": articles_stage,
        "requirements_stage": requirements_stage, "source_sampling_stage": source_sampling_stage,
        "translation_sampling_stage": translation_sampling_stage, "semantic_stage": semantic_stage,
        "translation_stage": translations[0] if translations else None,
        "ocr_candidate_stage": ocr_stage, "text_candidate_stage": text_candidate_stage,
        "current_artifacts": artifacts,
        "current_artifact_maps": artifacts,
        "manifest_path": manifest, "candidate": candidate}
