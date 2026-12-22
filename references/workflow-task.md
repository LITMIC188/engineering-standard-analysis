# Workflow translation task

`workflow_task.py` exports and imports one translation task through a local JSON/file boundary. It does not invoke a model or claim a model call occurred.

Export:

```text
python scripts/workflow_task.py export --request <request.json>
```

The request follows `schemas/workflow_export_request.schema.json`. By default it binds one source block to the currently validated #6 `ready_for_draft` scope, optionally includes explicitly named context blocks from the same candidate package, and records the expected model/effort. For H1 evaluation only, a request may explicitly set `evaluation_only=true` and provide `requirements_stage_manifest_path`. That path must resolve to a trace-bound pending requirements import for the same job, source, advance, candidate and exact selected source text. Each selected block needs a typed engineering or safety-critical requirement; ordinary or unknown tiers remain ineligible. Evaluation tasks carry `source_mode=pending_review`, `source_status=source_pending_review`, `pass_eligible=false` and `human_reviewed=false`, and bind the requirements-stage outputs into their dependencies. The CLI writes `task.json`, `task.md`, `task-status.json`, then `stage-manifest.json` under the registered job's `workflow-stages/<stage_id>/`. A newly exported task starts at `waiting_model` with `execution_evidence_status=not_observed`.

Import:

```text
python scripts/workflow_task.py import --request <request.json>
```

The request follows `schemas/workflow_import_request.schema.json`. The result file follows `schemas/workflow_result.schema.json`; its `result` must identify the exact source `block_id` and provide a non-empty `translation`. Its single `evidence_refs` entry must point to a local JSON `codex_task_trace` and match that file's SHA256. The trace binds the task id, request/input hashes, model, effort, result content hash, task reference and capture time. Its `raw_record` path and byte hash bind the original retrievable task record. A `user_export` requires `user_confirmed=true` in that bound record. These checks bind files and fields; they do not authenticate an account or model identity.

Before import, the CLI revalidates the current #2 registration, #6 scope, source candidate, quality controls and all dependency hashes. Stale source, changed dependencies, a non-ready block, wrong model/effort, missing trace, or conflicting attempt is rejected/blocked without upgrading an existing task. Each logical task accepts one import; another translation attempt requires a fresh export and task id. Imported drafts always have `human_reviewed=false`; controlled evidence remains `test_only`.

Downstream workflow stages consume translations through `workflow_task.load_translation_stage(stage_manifest_path, allow_controlled_test=...)`. This typed consumer verifies the import stage, original result and raw execution record, rechecks the current source chain, and recomputes the saved translation and report before returning the draft. Evaluation-only translations require the explicit `allow_evaluation_only=True` consumer option; ordinary article loading and other default consumers reject them. `draft_articles.build` has a matching explicit evaluation request mode, independently revalidates the typed pending requirements stage even when no translation is supplied, and retains the pending/pass-false/unreviewed facts in its report. Only semantic review may consume evaluation-only articles, and its task, report, cards and import report preserve the same source and requirements lineage.

Exit status is 0 for complete/idempotent work, 2 when model/evidence or other external review is still required, 3 for invalid requests/evidence, and 4 for stale content or immutable-stage conflicts. All local stage manifests record hashes for their inputs and fixed registered outputs. The hashes show content integrity, not authorship.
