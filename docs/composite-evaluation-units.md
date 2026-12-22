# Composite evaluation source units

Use `scripts/evaluation_units.py import --request <request.json>` when one reviewable
sentence spans several original source fragments. This is an evaluation-only
route. Original candidates, task results, and human annotations remain unchanged.

The import request binds the registered job, source candidate, source advance,
pending requirements stage, and a `units_path` document. Each unit names a typed
engineering or safety requirement's `anchor_block_id` and at least two exact
`source_spans` (`block_id`, Unicode `start`, `end`, `quote`). Spans must be in
contiguous reading order. The first and last spans may cover partial blocks;
interior text cannot be skipped.

`display_text` is the reconstructed reading text. `correction_note` explains its
differences from raw OCR; the unit retains both texts and their hashes. This
does not establish that a transcription is correct. A separate translation hash
binds `translation`. The stable `EU-…` identifier binds source identity, raw
spans, and displayed text, so changing a translation does not change the source
unit's identifier.

`scoped_confirmations` contains question and response paths. The importer checks
the associated pair, reconstruction, image, and content hashes and preserves the
record's exact scope. These are local records, not authenticated signatures. A
confirmation about an exception phrase does not approve an entire sentence or
freeze H1, and is not copied into new candidate answers.

Validate with `scripts/evaluation_units.py validate --request <request.json>`.
The validation request names `schema_version`, `stage_manifest_path`,
`allow_controlled_test`, and `allow_evaluation_only`. Evaluation consumption must
be explicitly enabled; ordinary article consumers reject this stage. The typed
loader revalidates dependencies and recomputes saved outputs.

For independent semantic review, use the imported unit stage as
`articles_stage_manifest_path` in the existing semantic-review export request,
with the `EU-…` identifiers as `block_ids`. After importing an actual bound
review result, use the existing goldset export with the same requirements stage
and `candidate_scan_policy: "ocr_risk_v2"`. The new samples refer to the composite
text and require their own annotations. Safety leads cover the complete unit
when raw safety evidence is included, rather than guessing offsets from OCR to
reconstructed text.

All outputs remain evaluation-only, source-pending, unreviewed, and ineligible
to pass. Model review, scoped human confirmation, H1 freeze, professional
approval, blind evaluation, and measured human activity are separate evidence.
