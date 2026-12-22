# Verified source package for full analysis 1.0

## Purpose and status boundary

`full-analysis` can consume OCR text only through a frozen source package that it verifies again at the point of use. The package supplies evidence paths and byte hashes; its `verified_source.json` is an audit snapshot, not a bearer token. The consumer reloads the source files, verifies every package hash, and calls the existing `verify_source` rules again before it uses reviewed page text for requirements or page coverage.

`source_checked` means the supplied source and OCR evidence passed the source verification gate. It does not approve requirement interpretation, applicability, engineering rationale, product conformity, or professional sign-off. Annotation gaps remain visible; source completeness is not silently promoted by consuming this package.

## Public command

The optional argument preserves the current local-parser behavior when omitted:

```powershell
python -X utf8 scripts/esa.py full-analysis --clauses run/job/clauses.json --annotations run/job/annotations.json --source-verification run/job/source-verification.json --out run/job/full-analysis
```

The output directory must not already exist. A rejected package produces exit code 2 and no analysis directory. A successful call writes the same requirements matrix, review queue, report, and manifest as the existing command, with a `source_verification` manifest section describing the consumed package and its direct dependencies.

## Package contract

The package is UTF-8 JSON with duplicate keys rejected. Unknown and missing fields are errors. Version 1.0 has exactly these top-level fields:

```json
{
  "schema_version": "1.0",
  "evidence": {
    "clauses": {"path": "clauses.json", "sha256": "<64 lowercase hex>"},
    "extraction": {"path": "extraction.reviewed.json", "sha256": "<64 lowercase hex>"},
    "checklist": {"path": "checklist.json", "sha256": "<64 lowercase hex>"},
    "source_review": {"path": "source-review.json", "sha256": "<64 lowercase hex>"},
    "article": {"path": "03_Original_Verified.md", "sha256": "<64 lowercase hex>"},
    "inventory": {"path": "inventory.json", "sha256": "<64 lowercase hex>"},
    "heading_registry": {"path": "heading-registry.json", "sha256": "<64 lowercase hex>"},
    "verified_source": {"path": "verified-source.json", "sha256": "<64 lowercase hex>"}
  }
}
```

Every evidence reference has exactly `path` and `sha256`. Relative paths resolve from the package file's directory. The `clauses` evidence path must resolve to the exact file passed using `--clauses`. `extraction` must declare `kind: raw_ocr`, contain one page row per locally parsed PDF page, and include its raw OCR artifact hash and per-page image paths, hashes, and review records. The package itself does not make OCR or review evidence genuine; it preserves and rechecks the supplied records.

## Consumer validation

Before creating output, the CLI:

1. Reads the package and referenced JSON with duplicate-key rejection. It rejects unknown/missing package and evidence-reference fields, malformed SHA256 values, unreadable paths, or mismatched file hashes; evidence object shapes otherwise follow the existing `verify_source` contract, including supported inventory extension fields.
2. Confirms the clauses path matches `--clauses`, then resolves the clauses source PDF and verifies the extraction, raw OCR artifact hash, complete page inventory, every page image hash and review record, canonical article, inventory, and heading registry. Raw/image hashes are checked even when OCR text happens to match the local parser.
3. Requires a fresh complete `source_checked` result, then compares the snapshot's source path/SHA, canonical clauses hash, article SHA, heading registry hash, checklist, inventory, source-review record, and explicitly empty `blockers: []` with current evidence. It also hashes the file named by the snapshot's `article_path`; that path may differ from the package's `article` path only when both files match the same snapshot article SHA. A status string by itself never passes.
4. Uses the verified OCR extraction's page text for requirement quote traceability, source inventory, and page coverage. The page locator set is checked against the local PDF parser's actual page inventory.
5. Writes the manifest with hashes for the package, every referenced evidence file, the source PDF, the raw OCR artifact, each page image that was reviewed, and the snapshot article file.

Any stale or changed source file, OCR artifact, image, clauses file, snapshot, canonical article, or heading registry blocks analysis. The verifier uses explicit evidence records and local hashes; no OCR backend runs and no network call occurs.

## Contract tests

The public subprocess seam is `scripts/esa.py full-analysis`. Synthetic fixtures must label source review as synthetic and assert that outputs remain draft/unapproved. Positive coverage verifies that a complete OCR fixture yields a matrix while incomplete annotation coverage remains incomplete. Negative coverage rejects altered source/OCR/clauses/snapshot/article/registry/page-image bytes, missing pages, false snapshot status, duplicate JSON keys, and unknown package fields. The no-package invocation continues to exercise the original local-parser path.
