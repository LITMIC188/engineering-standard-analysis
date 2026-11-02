# Local workflow CLI

`scripts/workflow.py` accepts a strict `schemas/workflow_request.schema.json` document through four public commands:

```text
python -X utf8 scripts/workflow.py plan --request <request.json>
python -X utf8 scripts/workflow.py run --request <request.json> [--through <node_id>]
python -X utf8 scripts/workflow.py resume --request <request.json> [--through <node_id>]
python -X utf8 scripts/workflow.py status --request <request.json>
```

The request names a policy-authorized `job_root`, a policy file, a safe `run_id`, `cache_mode: off`, and a DAG of nodes. Every node uses one fixed `command_kind` and a known request shape; the workflow constructs a Python argv for its in-repository CLI and never accepts a shell command. A first `register_pdf` node may bootstrap a job from a read-only PDF that is outside configured job, production, and review-vault roots. Otherwise, provide the existing registered manifest path.

Each run stores its plan, request copies, node attempts, typed output references, and run manifest under `<job_root>/workflow-runs/<run_id>/`. A held exclusive lock rejects another writer. Completed nodes are revalidated against their request and typed outputs before reuse. A changed source, output, or dependency marks the node stale. Interrupted attempt directories remain intact; a retry receives a new attempt and stage identity.

An external-model export enters `waiting_model` and is retained while its import waits for the named result file. `resume` does not rerun the export. When the import validates and commits the result, the export node is marked consumed and the workflow can complete. `waiting_human`, `blocked`, `failed`, and `stale` remain visible in the JSON response and run manifest.

See [workflow machine cache](workflow-cache.md) for `cache_mode`, the supported typed cache adapters, validation and inspection behavior, and stages that remain uncached.

The fixed adapters currently cover PDF registration, source text/OCR/review/advance, translation and requirements tasks, articles, semantic tasks, sampling, reference checks, audit bundles, review-Vault plan/apply/verify/rollback, package-review submit/status, historical import, activity reports, quality record/status/recheck/resume, goldset export/freeze/evaluate, cache inspection, and review-impact comparison. Review-Vault apply and rollback require their own explicit `allow_write: true` and a policy-allowlisted independent review root. Completed rollback is revalidated from its typed report and committed apply transaction without replaying the mutating CLI; created files must remain absent and same/preexisting files must retain their recorded bytes. Package status uses the same complete request and stage identity as the original submission; completion verifies its live typed evidence. Quality resume accepts deferred reviewer-event files only through a workflow-bound raw-byte hash and revalidates the exact resolution from public quality history. Impact comparison revalidates the current typed stage through its public loader and remains not cacheable. Other command kinds declared in the request schema stop as `blocked`; they are extension points, not shell passthroughs.
