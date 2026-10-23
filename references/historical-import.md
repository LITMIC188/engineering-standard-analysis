# Historical batch import

`historical_import.py import --request <JSON>` records a historical batch under the registered job's `workflow-stages/<stage_id>/` directory. It keeps the batch's aggregate acceptance, machine-check status, open facts, and professional review status as separate records. It never turns an aggregate count into per-item review records.

The request schema is `historical_import_request.schema.json`. It names the ready #2 job, an immutable batch JSON, an explicit mapping JSON, and the registered PDF `source_sha256`. The batch's `standard_id`, `edition`, and source SHA must match that job. The batch and mapping are schema-checked; every historical evidence reference carries a local path and byte SHA-256. Verified input files are bound into the stage manifest. Missing or changed evidence is listed as unresolved and cannot support a positive status.

`input_kind`, `evidence_kind`, and `allow_controlled_test` are explicit. A test-only import requires synthetic input and explicit controlled-test authorization. Its `test_only` provenance is copied to all three reports. An actual claim requires user-provided input; the CLI records the claim and binds its references but does not authenticate a person or their professional qualifications.

The required reports are:

- `batch-acceptance.json` preserves the two aggregate counts and the claimed and effective batch acceptance status.
- `status-map.json` preserves the claimed and effective machine and professional review statuses. Each original open fact remains present; only an explicit `resolved_by_follow_up` mapping with verified source and follow-up evidence marks it resolved.
- `unresolved.json` lists open facts, mapping conflicts, positive claims without verified evidence, and missing or changed evidence.

The stage manifest is committed last. Repeating the same request against the same `stage_id` returns an idempotent result. Existing raw history is read only. A report can be committed while the CLI returns exit code 2 when evidence is unresolved; the report's `status` values describe the historical business state independently from the stage manifest's `complete` status.

For a synthetic check, use 760 translation blocks and 283 requirements as aggregate counts. Those values remain counts in the report; they do not become 1,043 individual review records. This fixture only verifies importer behavior and is not a replay of the actual historical batches.
