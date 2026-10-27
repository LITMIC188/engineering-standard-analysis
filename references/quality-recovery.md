# Quality pauses and recovery

`quality_control.py record|status|recheck|resume --request <request.json>` manages an append-only control chain for one registered standard/version. Source and translation pauses affect only their documented dependent stages. Ordinary consumers must pass the current stage gate; diagnostic rechecks do not grant consumption or professional approval.

`record` binds a substantive defect to its actual sampling population and target stage. Formatting observations remain separate. `status` reports the current pause set, stage-local epoch, and stale resolutions. See the corresponding `quality_control_*_request.schema.json` files for exact request fields.

Recovery uses the complete stage population, including unsampled items:

1. Supply a complete typed source revision or a source-bound translation revision to `recheck`. Bind every currently active pause ID for the source or translation phase.
2. Deterministic checks rerun the affected defect classes. Semantic classes, unknown defects, and number/unit checks without extractable original PDF text require an independent model task. Export with `model_task_id` and `expected_model_producer`; the committed `recheck-model-task.json` binds the full population, original PDF/page and any page-image locator, revised content, and rule signatures. The CLI remains blocked with `waiting_model`.
3. Import a result through a new `recheck` request with `model_task_stage_manifest_path` and `model_result_path`. The original export request controls task identity and expected producer. Exact item/category coverage, task signatures, Unicode spans, and the common trace/raw-record protocol are verified. Missing execution evidence cannot clear a defect. Findings or unresolved checks prevent recovery.
4. Complete every item/category in `required-human-review.json`. Each actual review must bind its reviewer, time, original evidence file/hash, exact revised item hash, and recheck report hash. One person may cover several required roles; configuration and file hashes do not authenticate qualifications or prove reading occurred.
5. Submit `resume` with the exact pause references, recheck stage, accepted revision, and complete reviewer events. New defects, stale inputs, missing reviews, changed evidence, or unapproved test lineage prevent recovery. Resume creates an immutable resolution event; it does not replace previous records or publish knowledge.

Every recheck commits `recheck-report.json`, `required-human-review.json`, and `rules-manifest.json`; model-task output is added when needed. The rules manifest contains stable component names and content signatures as data, without executing historical source code. A rule-version change makes affected old resolutions stale and reopens their pauses. A fresh recheck and fresh bound human review can supersede the old resolution. The latest resolution for each pause controls its effect, so switching back to an earlier rule version cannot revive an older accepted revision. Epochs retain the entire relevant event history and current rule effectiveness.

Replaying the same resume ID and request is idempotent and reports current pause state; it never clears a later pause. A new request must use a new identity. Ordinary downstream artifacts from an old epoch must be rebuilt against the currently accepted source/translation basis.

Synthetic and controlled-test inputs require explicit current `allow_controlled_test: true` and remain `test_only`. Automated fixtures do not create actual model execution, actual human review, H1, or Obsidian visual acceptance evidence.
