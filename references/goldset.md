# Goldset annotation and blind evaluation

`goldset.py` manages a local, single-reviewer annotation set. It does not call a model, publish standards, or authenticate the person named in a confirmation record.

## Prepare samples

Run `goldset.py export --request <request.json>`. The request schema is `goldset_export_request.schema.json`; it binds a registered job and typed requirements import stage, plus a typed semantic review stage for paired mode. Set `source_only=true` and omit `semantic_stage_manifest_path` for source-only export. Loaders revalidate source identity, dependency hashes, and exact source spans. The export writes `annotation-task.json`, `samples.json`, and `preview.md` under the job's `workflow-stages/<stage_id>/` directory.

Samples have stable independent IDs and one of `number`, `unit`, `negation`, `condition`, or `safety`. Number, unit, negation, and condition candidates come from exact source-text scans. Safety candidates come only from explicitly safety-critical typed requirements. Selection does not depend on what the semantic model reported, so a missed model finding can still be evaluated. Candidates are review leads rather than truth labels. Source and translation spans use Unicode code point offsets and exact quotes; content hashes bind each sample to the typed tasks. Repeated sample content is deduplicated.

Source-only samples carry `translation_required=false`, null translation text/span/hash, and a source locator bound to the original PDF path, page, block, and SHA-256. This allows Chinese-source review without inventing a translation. Paired mode still requires a typed translation.

## Freeze answers

Copy the sample signature and IDs into an annotation document conforming to `goldset_annotations.schema.json`. Every sample needs exactly one `answers` entry. Set `uncertain` when a human cannot decide; uncertain entries cannot carry definite expected findings. Every finding must repeat the sample's category and exact source span; paired samples also require an exact translation span, while source-only samples require a null translation span.

Run `goldset.py freeze --request <request.json>`. The request uses `goldset_freeze_request.schema.json`; `annotations_path` points to the user-supplied annotation JSON and the request supplies `task_id` plus the expected model, effort and role for the blind task. Set `test_only=true` for controlled fixtures; the produced answers then have `human_confirmed=false` and `evidence_kind=test_only`. A synthetic or test-only source chain cannot be promoted to actual H1 by setting `test_only=false`. For a real frozen set, the annotation document must carry `human_confirmed=true` and a `confirmation` object with reviewer name and timezone-aware timestamp. The stage writes separate `blind-input.json` and `answers.json` plus `goldset-manifest.json`. Blind input is a complete `semantic_review` task using the shared trace protocol and goldset's own five-category result schema. It contains sample text and source provenance, but no expected findings, answer path, or answer hash. Files remain local; this is not operating-system access isolation.

## Evaluate

Run `goldset.py evaluate --request <request.json>` with a frozen stage and its result file. Evaluation rebuilds the export samples from typed source stages and the freeze outputs from the user annotation file, verifies the standalone blind task and execution trace, and checks that every model span quote exactly matches its bound text. Source-only findings must have a null translation span. Finding categories are matched literally against the five goldset categories; semantic review's distinct categories are not relabeled as goldset classes.

The report gives TP, FN, FP, positive finding denominators, evaluable and negative sample counts, uncertain counts, recall availability, and missed finding IDs plus their sample IDs and exact source/translation spans by category. Duplicate identical findings count once. Uncertain samples are excluded from TP/FN/FP. A category with no positive expected findings has `recall_status=insufficient_evidence`; the overall report is `insufficient_evidence` without a bound task execution trace or any evaluable samples.
