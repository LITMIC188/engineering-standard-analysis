# Package review CLI

`scripts/package_review.py` records a human package-level decision from the
review materials committed by `review_vault.py`. It consumes the registered job,
the current audit-bundle stage, the review-vault verification stage, the submitted
decision, and the reviewer configuration. It writes only to the job's registered
`workflow-stages/<stage_id>/` directory.

## Commands

Both commands take one UTF-8 JSON request with schema version `1.0` and strict
fields. Paths identify already-created local artifacts; the request names the job
manifest, bundle stage manifest, review-vault verify stage manifest, decision,
reviewer configuration, and whether controlled test evidence is allowed.

```text
python scripts/package_review.py submit --request <request.json>
python scripts/package_review.py status --request <request.json>
```

`submit` validates the current job and bundle, confirms the review-vault proof,
checks exact package and reviewer scope, applies current quality controls, and
records the decision. Its JSON result reports `accepted`, `revise_requested`, or
`held`; blocked conditions remain pending for follow-up. `status` reads and
revalidates the named current snapshot and its live source evidence. It does not
write a stage or append a ledger event.

Acceptance requires resolved requirements with known requirement levels and risk
tiers, known source-block risk, current authorized reviewer roles, resolved
exceptions, and current approval and authorization evidence. Required machine
checks must have run; semantic review may instead be marked
`not_applicable_source_only` when the audit bundle proves a Chinese source-only
scope. The audit package's `professional_approval` flag remains false: a recorded
review decision does not convert machine state into professional approval.

For a Chinese source-only package, article construction uses the checked Chinese
source directly. The workflow does not export or import translation or semantic
model tasks; the bundle records semantic review as not applicable on its
source-only basis. A public reference-check stage still runs before acceptance.

## Decision and evidence

The decision records a submission ID and time, reviewer ID and roles, exact
standard/edition/topic/package identity and item hashes, package version, quality
epoch, exception dispositions, decision, and evidence kind. An accept requires
current approval evidence and reviewer-authorization evidence verified inside the
review Vault transaction. The decision binds its declared scope to the current
package, version, epoch, and item hashes, and references each Vault-verified
attachment by its byte hash. Ordinary attachment content is not parsed or
automatically checked for semantic relevance, scope, or actual reading. A
source-pending exception separately requires structured specialist closure
evidence matching the exact exception and source locators; this does not erase
the original exception or rewrite source facts.

Reviewer configuration declares authorized roles and exact package scope. Role
strings and JSON completeness are workflow controls; they do not establish a
person's identity, qualifications, authority outside this local workflow, or
that the person actually read the material. The recorded result is a package-level
review event, not a fabricated item-by-item sign-off.

`evidence_kind` is `actual` or `test_only`. A submission is marked `test_only`
when any required upstream material is controlled or test-only. Test-only
submissions are synthetic workflow demonstrations; they are not actual human
review, source evidence, or production-vault approval. Actual evidence labels do
not make the CLI a credential or certification system.

## Immutable history and currentness

Each successful submit commits a stage containing `submission.json`,
`ledger.json`, and `stage-manifest.json`. The ledger is an append-only snapshot:
each event is a complete submission and its prior events remain an exact prefix.
Each historical event is checked against its original request, decision,
reviewer configuration, evidence hashes, and stage origin. A later decision does
not overwrite earlier decisions.

`status` reports the event for its requested stage only if that event still
matches the current bundle, Vault proof, and quality epoch. Historical ledger
entries remain audit history; they do not imply that a previously accepted event
is still current after the package, evidence, or quality state changes. The
consumer loader likewise revalidates a snapshot before exposing its typed result.

Repeating an identical submission for an existing stage ID is idempotent. Reusing
that ID for changed inputs or decision data is a conflict. A different stage ID
may append a new event while preserving the ledger prefix. Partial or conflicting
stage writes are not repaired in place; inspect the job artifacts and use a new
stage ID after resolving the cause.

The writer creates an exclusive lock in the workflow-stages directory. A second
writer fails while that lock exists. If a process stops during a possibly partial
stage commit, the lock is retained intentionally: inspect the stage directory and
manifest before removing the stale lock manually. Never remove a lock while a
writer may still be active. The CLI does not silently break a lock or replace
existing evidence.

Hashes prove byte identity and bind workflow artifacts. They are not digital
signatures, identity proof, qualification checks, legal approval, or product
certification. All tests for this feature use synthetic/test-only inputs; they do
not read raw PDFs, use real-person attestations, or write to a production Vault.
