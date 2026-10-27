# Workflow machine cache

`workflow.py` requires `cache_mode: "off" | "read_write"`. Use `off` to disable caching; `read_write` only considers stages with a complete, known signature. Run state remains under `workflow-runs/<run_id>/`; immutable cache records are stored beneath the policy-authorized job root in `workflow-cache/`.

The current cache adapters are `source_text`, `source_ocr`, and `articles_build`. Source-text signatures bind the registered job and source artifacts, the actual `pypdf` version, normalized request parameters, runtime, relevant schemas, and the implementation files in its validator/execution closure. OCR signatures additionally bind the native PDF path, backend configuration and referenced files, renderer/Python/worker executables, model files, OCR parameters, and runtime versions. A controlled OCR backend is cacheable only with `input_kind: "synthetic"`; its signature retains `execution_kind: "controlled_test"` separately from the input kind. The controlled OCR path is covered by synthetic fixtures only. Actual RapidOCR caching is not validated here and remains unavailable unless the configured runtime can report its pinned RapidOCR version and ONNX Runtime version.

`articles_build` is cacheable only after its current typed scope/QC checks pass and its full input lineage can be verified. For translated content, the signature binds the original task, attempt, producer, effort/model identity, task export, result, trace, and raw task record, in addition to the source/candidate stage inputs and relevant implementation/schema files. The cache rechecks the original typed artifacts and current QC before reuse. Translation exports/imports themselves are not cached or replayed.

A hit reopens the original request and revalidates the original typed stage, every declared input, output bytes, source/job identity, and the current quality-control state. The workflow response points to the original output paths and records the original run/node identity, original adapter elapsed time, and current lookup elapsed time. It does not manufacture a new model execution or new task identity. Downstream nodes receive the actual reused paths through workflow input references.

Records are immutable and written under an exclusive per-key lock with the manifest committed last. A corrupt record is reported `invalid`, is not consumed, and is preserved; the workflow executes a fresh node attempt and retains the corrupt bytes. Inspection is read-only:

```powershell
python -X utf8 scripts/workflow_cache.py inspect --request <workflow-request.json>
```

`inspect` requires a strict workflow request and checks matching cache records against the current job policy, quality gate, signatures, original request, typed stage validators, and recorded output bytes. It independently recomputes each original request signature against current dependencies and requires it to match the record key. A workflow hit additionally requires the requested signature to match; self-reported key material is insufficient. Inspection does not create a cache directory or repair invalid evidence.

Cache keys are content-addressed to the verified request and dependency closure. A changed signature therefore cannot reuse an entry for the previous signature; this is key separation, not a global or in-place invalidation service. Existing historical records are retained.

Stages without a complete signature remain `not_cacheable`; no signature is guessed from labels. Model exports that are waiting for external execution, model result imports with task/attempt/trace identity, human review or decision stages, quality-control actions, gold-set freezes, Vault transactions, and activity records are not replayed from cache. `cache_mode` affects machine lookup only; resume still follows workflow completion and waiting-state rules. Cache lookup/adapter time is machine elapsed time and is not human labor evidence or proof of a time-reduction target.
