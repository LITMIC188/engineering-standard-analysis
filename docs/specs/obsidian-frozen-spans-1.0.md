# Frozen source span binding for Obsidian requirements

**Contract:** `frozen_block_spans_v1`  
**Interface:** B-接口-02 `render_obsidian_markdown`; its output remains consumable by B-接口-05 `publish_obsidian_bundle`.

## Scope

This opt-in mode supports a requirement whose exact source evidence occupies one or more already frozen `clauses.blocks`. It consumes the frozen source and heading registry without rewriting source text or synthesizing frozen blocks. The legacy mode remains the default and retains its existing single-block `block_id` + contiguous `quote` checks.

The requirements document must use one binding mode consistently. Set `source_binding_mode` to `frozen_block_spans_v1` on every requirement row in that document. Unknown modes and mixed-mode documents fail closed. The mode is opt-in; no mode preserves legacy behavior.

## Required metadata

Every span includes `sequence`, `block_id`, `clause_id`, `start`, `end`, `quote`, and `source`.

- `sequence` is an integer sequence beginning at 1 with no gaps or duplicates.
- `block_id` identifies an existing frozen clauses block.
- `start` and `end` are 0-based Python Unicode codepoint offsets into that block's `original_text`; `end` is exclusive.
- `quote` must exactly equal `original_text[start:end]` and must not be empty.
- `clause_id` must equal the actual frozen block clause. Cross-clause spans are allowed when this field truthfully identifies the source block's clause.
- `source` must match the frozen block's file, SHA-256, PDF page, page kind, and locator. If standard ID or edition is present, it must match the requirements document.

The requirement row's `block_id`, `clause_id`, and `source` bind to the first span. Its `quote` must equal the ordered span quotes joined by one newline. Bindings are checked against the already verified clauses digest, source digest, canonical article, and heading registry digest. Invalid offsets, wrong source locations, missing blocks, false clause attribution, or ambiguous/missing metadata are rejected before staging.

The row also requires an explicit `heading_id`. The renderer resolves that ID in the verified registry, checks that the heading belongs to the row's primary clause, verifies the title occurs in the actual heading block, and verifies that block's source location. It does not require the heading block ID to equal the requirement view ID.

## Draft and reference states

This mode accepts only requirement status `draft` or `blocked`. It does not create approval evidence or change status. The existing global `source_complete` gate remains active and must reflect actual coverage evidence; reference closure remains a separate field and is not inferred from `source_complete`.

Rendered notes show each span in sequence with physical PDF page (or source locator), frozen block ID, actual clause ID, and exact quote. Existing engineering note text and status are displayed as readable prose. Other annotation metadata remains in the input requirements evidence rather than being printed as raw JSON in the note. Each `reference_id` is displayed with the matching `reference_closure.references` status; when no closure record exists, the note says that closure evidence is missing and remains to be verified.

## Validation seam

Exercise the public B-接口-02 CLI into isolated staging, then pass the same request and staging bundle through the B-接口-05 CLI dry-run preflight. Tests should prove a same-clause multi-block requirement and an explicitly attributed cross-clause span render and survive publication preflight, while invalid block/quote/offset/sequence/source/clause/heading, mixed/unknown modes, and approved rows fail before staging writes. Legacy single-block inputs remain accepted by the old path.
