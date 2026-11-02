"""Retain a dual-standard synthetic acceptance run through the public workflow CLI.

Run with ``python -m tests.workflow_full_harness --out NEW_EMPTY_DIRECTORY``.
The output is test evidence, never actual human or model acceptance evidence.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import platform
from typing import Any

from tests.workflow_full_driver import canonical, digest, prepare_scenarios


def portable(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {key: portable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [portable(item) for item in value]
    return value


def run_pair(root: Path) -> dict:
    """Leave requests, responses, all committed artifacts and Vault files intact."""
    from tests.workflow_full_core import build_core
    from tests.workflow_full_review import build_review
    from tests.workflow_full_aux import build_reference, build_aux

    scenarios = prepare_scenarios(root)
    results = []
    for ctx in scenarios:
        core = build_core(ctx)
        reference = build_reference(ctx, core)
        review = build_review(ctx, core, reference)
        auxiliary = build_aux(ctx, core, review)
        if digest(ctx.source_pdf) != ctx.source_sha256:
            raise AssertionError("Workflow changed an owned original PDF.")
        vault_files = [{"path": str(path), "sha256": digest(path)}
                       for path in sorted(ctx.vault_root.rglob("*")) if path.is_file()]
        if not vault_files:
            raise AssertionError("The complete workflow did not retain its test review Vault.")
        results.append({"label": ctx.label, "source_lang": ctx.lang, "job_id": ctx.job_id,
                        "source_path": str(ctx.source_pdf), "source_sha256": ctx.source_sha256,
                        "manifest_path": str(ctx.manifest_path), "vault_root": str(ctx.vault_root),
                        "vault_files": vault_files, "core": portable(core),
                        "reference_stage": str(reference), "review": portable(review),
                        "auxiliary": portable(auxiliary)})
    index = [{"relative_path": path.relative_to(root).as_posix(), "sha256": digest(path),
              "size_bytes": path.stat().st_size}
             for path in sorted(root.rglob("*")) if path.is_file()]
    index_path = root / "artifact-index.json"
    index_path.write_bytes(canonical({"schema_version": "1.0", "artifacts": index}))
    summary = {"schema_version": "1.0", "status": "complete", "input_kind": "synthetic",
               "evidence_kind": "test_only", "test_only": True,
               "platform": platform.platform(), "scenarios": results,
               "observations": scenarios[0].observations,
               "artifact_index_path": str(index_path), "artifact_index_sha256": digest(index_path),
               "limitations": ["Controlled model results and reviewer events are fixtures.",
                               "Machine elapsed time is not human effort.",
                               "No actual H1 freeze, professional signature or Vault UI acceptance is inferred.",
                               "This local run does not execute other CI platforms."]}
    (root / "summary.json").write_bytes(canonical(summary))
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    target = args.out.resolve()
    if not target.exists():
        target.mkdir(parents=True)
    report = run_pair(target)
    print(canonical({"status": report["status"], "evidence_kind": report["evidence_kind"],
                     "summary_path": str(target / "summary.json")}).decode("utf-8"), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
