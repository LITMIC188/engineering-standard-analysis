# Registered PDF text candidates

`source_text.py` is the #3 draft-only CLI. It reads a ready #2 registration and a strict UTF-8 JSON request:

```json
{
  "schema_version": "1.0",
  "manifest_path": "C:/jobs/JOB-001/manifest.json",
  "stage_id": "text-001",
  "source_lang": "en",
  "input_kind": "user_provided"
}
```

Run it with `python -X utf8 scripts/source_text.py --request <request.json>`. The stage is committed under the registered job at `source-stages/<stage_id>/`. The CLI emits UTF-8 JSON with `status`, `code`, `output_files`, and `next_steps`; exit codes are 0 for a committed candidate stage, 2 for a missing local reader, 3 for invalid inputs, and 4 for input or stage conflicts.

## Output and review state

The stage contains:

- `raw/extraction.json`: unmodified page text returned by the selected local extractor, with each physical page represented, including empty pages and warnings.
- `candidates.json`: page and text-block candidates with source SHA, physical page, stable block ID, language, and a locator. It is explicitly `unreviewed` with `source_complete: false` and lists unprocessed image/layout/attachment limitations.
- `inventory.json`: candidate or unknown entries for pages, chapters, normative annexes, tables, figures, and references. A scan that finds no item records an unknown entry; it does not establish absence.
- `preview.md`: readable page-by-page draft, including pages without extractable text and inventory limitations.
- `stage-manifest.json`: last-written commit marker binding the request, registered source identity, all #2 registration artifacts and the source by byte hash, output hashes, and its own canonical JSON hash.

The source SHA is the SHA-256 of the original PDF bytes. Block IDs are `B-` plus the first 20 hex characters of SHA-256 over canonical JSON `[input_identity, pdf_page, page_ordinal, kind]`; the stage ID is deliberately excluded, so identical inputs yield stable IDs across retries. Canonical JSON follows `job_contract.canonical_json`: UTF-8, sorted keys, compact separators, non-ASCII preserved, and one trailing LF. The stage manifest self-hash is calculated after omitting `manifest_sha256`.

The stage manifest lists the input paths and SHA-256 digests for the registered source PDF, `manifest.json`, `capabilities.json`, `preflight-report.json`, and policy file. Consumers must hash these actual files again. `source_contract.validate_stage(stage_manifest_path, expected_stage_type=...)` validates the committed manifest, its self-hash, every listed input and output hash, path containment, registration identity, and stage identity before returning output paths. `verify_existing_stage()` applies the same integrity check for idempotent CLI replay. Same request plus valid files is idempotent; changed request, drifted input, incomplete output, or modified artifact conflicts and is never overwritten. Start a new attempt with a new `stage_id`.

Text extraction does not reconstruct image text, vector figures, complex tables, embedded attachments, or cross-page table relationships. Image-region and empty-page warnings remain visible, and candidate inventory labels are not completeness assertions. None of these outputs constitute source checking, human review, engineering approval, or a frozen source.
