# Audit bundle staging

`audit_bundle.py render --request <json>` creates a versioned, review-only bundle under the registered workflow job's `workflow-stages` directory. It never writes to a live Obsidian vault. The request binds the job manifest, one typed article stage, one or more typed requirements stages, and a typed sampling stage. Optional semantic and reference stages are checked and reloaded when supplied; when absent, the bundle records `not_executed`.

Every package note is `draft` with review status `pending`. Machine checks do not grant professional approval. Applicability gaps, unresolved source references, semantic findings, and optional review cards remain visible in the package and conflict queue.

The stable package ID is derived from source identity, topic, and sorted, explicit test-item IDs. Requirement IDs and their complete current content remain listed separately. A changed interpretation therefore keeps its stable ID and receives another versioned note path, preserving the earlier version. Reused test-item IDs that point to different requirements, or same-ID conflicting requirement content, enter the identity conflict queue instead of being selected silently.

Each package and identity-map entry includes sorted per-item projections with a canonical `content_sha256`. The projection binds only that item's typed requirement rows, exact source blocks, and matching semantic/reference results or cards. Operational task IDs and unrelated stage-wide evidence are excluded from the item hash; package versions still bind the full stage evidence and current quality epoch. Open applicability/source-scope, semantic/reference, conflict, and not-executed conditions are explicit scoped exceptions. Unlocated findings conservatively affect the whole package.

The stage includes `bundle-manifest.json`, `identity-map.json`, a source locator index, an Obsidian Bases view, relative source links, and any validated local source-page images needed by cited pages. Attachment paths must remain inside the bound candidate stage and match the declared SHA-256. No remote images are fetched.

`load_bundle_stage(path, allow_controlled_test=False)` is the downstream typed consumer. It independently authorizes synthetic test-only evidence, checks that the saved epoch is still current, validates the workflow stage, reloads all typed dependencies, recomputes item projections, exceptions, notes, links, Bases data and attachment hashes, then compares the full output set with committed bytes. It returns the verified `packages`, `exceptions`, and `quality_epoch` for downstream reviewers. A consumer must pass `allow_controlled_test=True` on its own call to accept a synthetic test-only bundle.

If the quality-control gate pauses the job, rendering emits only an `audit_bundle_blocked` diagnostic stage. It does not load upstream body stages or create bundle notes. After recovery, a new stage ID is required.
