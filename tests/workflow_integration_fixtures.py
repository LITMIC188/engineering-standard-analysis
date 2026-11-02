"""Test-owned helpers for public workflow integration tests."""

from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import shlex
import sys


def prepare_review_bundle(root: Path) -> tuple[Path, Path, Path, Path]:
    """Build the existing synthetic typed bundle and isolated Vault fixture."""
    from tests import test_review_vault_cli as rv_tests

    return rv_tests.ReviewVaultCliTests().prepare_bundle(root)


def write_fake_obsidian(root: Path, review_root: Path, vault_name: str) -> tuple[Path, Path]:
    """Create an independent fake CLI process that reads actual Vault bytes."""
    fake = root / "fake_obsidian.py"
    config = root / "fake_obsidian.json"
    log = root / "fake_obsidian.jsonl"
    config.write_text(json.dumps({"review_root": str(review_root), "vault_name": vault_name,
                                  "log_path": str(log)}, ensure_ascii=False), encoding="utf-8")
    fake.write_text(
        "from __future__ import annotations\n"
        "import json, sys\n"
        "from pathlib import Path, PurePosixPath\n"
        "config = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))\n"
        "args = sys.argv[2:]\n"
        "root = Path(config['review_root']).resolve()\n"
        "def record(entry):\n"
        "    with Path(config['log_path']).open('a', encoding='utf-8') as stream:\n"
        "        stream.write(json.dumps(entry, ensure_ascii=False) + '\\n')\n"
        "if args == ['help']:\n"
        "    record({'args': args, 'ok': True})\n"
        "    print('read vault info')\n"
        "    raise SystemExit(0)\n"
        "if len(args) < 2 or args[0] != 'vault=' + config['vault_name']:\n"
        "    record({'args': args, 'ok': False})\n"
        "    raise SystemExit(2)\n"
        "if args[1:] == ['info']:\n"
        "    record({'args': args, 'ok': True})\n"
        "    print(str(root))\n"
        "    raise SystemExit(0)\n"
        "if len(args) == 3 and args[1] == 'read' and args[2].startswith('path='):\n"
        "    relative = args[2][5:]\n"
        "    posix = PurePosixPath(relative)\n"
        "    if posix.is_absolute() or not posix.parts or any(part in ('', '.', '..') for part in posix.parts):\n"
        "        record({'args': args, 'ok': False})\n"
        "        raise SystemExit(2)\n"
        "    target = root.joinpath(*posix.parts).resolve()\n"
        "    if not target.is_relative_to(root) or not target.is_file():\n"
        "        record({'args': args, 'ok': False})\n"
        "        raise SystemExit(2)\n"
        "    payload = target.read_bytes()\n"
        "    record({'args': args, 'ok': True, 'relative_path': relative})\n"
        "    sys.stdout.buffer.write(payload)\n"
        "    raise SystemExit(0)\n"
        "record({'args': args, 'ok': False})\n"
        "raise SystemExit(2)\n", encoding="utf-8")
    launcher = root / ("fake_obsidian.cmd" if os.name == "nt" else "fake_obsidian")
    if os.name == "nt":
        launcher.write_text(
            "@echo off\r\n"
            f'"{sys.executable}" -X utf8 "{fake}" "{config}" %*\r\n'
            "exit /b %errorlevel%\r\n", encoding="utf-8")
    else:
        launcher.write_text("#!/bin/sh\nexec " + " ".join(shlex.quote(value) for value in
                            (sys.executable, "-X", "utf8", str(fake), str(config))) + " \"$@\"\n",
                            encoding="utf-8")
        launcher.chmod(0o755)
    return launcher, log


def prepare_package_submission(root: Path) -> dict:
    """Prepare controlled review materials, leaving submission to the workflow."""
    from tests.package_review_fixtures import build_package_review_bundle
    import subprocess

    paths = build_package_review_bundle(root, suffix="workflow-package")
    manifest, bundle_stage = paths["manifest"], paths["bundle_stage"]
    review_root = paths["review_root"]
    bundle = json.loads((bundle_stage.parent / "bundle-manifest.json").read_text(encoding="utf-8"))
    package = bundle["packages"][0]
    executable, _ = write_fake_obsidian(root, review_root, "Controlled Review")

    def invoke(command: str, request: dict) -> None:
        path = root / f"package-{command}-request.json"
        path.write_text(json.dumps(request), encoding="utf-8")
        result = subprocess.run([sys.executable, "-X", "utf8", str(Path(__file__).resolve().parents[1]
            / "scripts" / "review_vault.py"), command, "--request", str(path)],
            capture_output=True, text=True, encoding="utf-8", check=False)
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)

    vault_request = {"schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": "package-apply", "bundle_stage_manifest_path": str(bundle_stage),
        "policy_path": str(paths["policy"]), "review_vault_root": str(review_root),
        "target_scope": "audit-packages", "vault_name": "Controlled Review",
        "obsidian_executable": str(executable), "allow_write": True, "allow_controlled_test": True}
    invoke("apply", vault_request)
    materials = review_root / "audit-packages" / "review"
    materials.mkdir()
    authority, approval = materials / "authority.txt", materials / "approval.txt"
    authority.write_text("Synthetic reviewer authorization; test_only.\n", encoding="utf-8")
    approval.write_text("Synthetic package review; test_only.\n", encoding="utf-8")
    scope_items = [{"item_id": item["item_id"], "content_sha256": item["content_sha256"]}
                   for item in package["items"]]
    scope = {"package_id": package["stable_id"], "package_version": package["package_version"],
             "items": scope_items}
    canonical = lambda value: (json.dumps(value, ensure_ascii=False, sort_keys=True,
                                          separators=(",", ":")) + "\n").encode("utf-8")
    decision = {"schema_version": "1.0", "submission_id": "workflow-package-001",
        "reviewer_id": "synthetic-workflow-reviewer", "submitted_at": "2026-10-28T12:00:00+00:00",
        **{name: bundle[name] for name in ("job_id", "input_identity", "standard_id", "edition", "source_sha256")},
        "package_id": package["stable_id"], "package_version": package["package_version"],
        "topic": package["topic"], "scope_items": scope_items,
        "scope_sha256": hashlib.sha256(canonical(scope)).hexdigest(), "quality_epoch": bundle["quality_epoch"],
        "exception_dispositions": [{"exception_id": item["exception_id"],
            "content_sha256": item["content_sha256"], "disposition": "accept"} for item in package["exceptions"]],
        "decision": "accept", "reviewer_roles": ["package_review", "engineering_review"],
        "approval_evidence": [{"path": "audit-packages/review/approval.txt",
            "sha256": hashlib.sha256(approval.read_bytes()).hexdigest()}], "evidence_kind": "test_only"}
    config = {"schema_version": "1.0", "reviewer_id": decision["reviewer_id"],
        "display_name": "Synthetic workflow reviewer", "evidence_kind": "test_only",
        "authorized_roles": decision["reviewer_roles"], "required_extra_roles": ["engineering_review"],
        "authorized_scope": {"standard_id": bundle["standard_id"], "edition": bundle["edition"],
            "topic": package["topic"], "package_id": package["stable_id"]},
        "config_evidence": [{"path": "audit-packages/review/authority.txt",
            "sha256": hashlib.sha256(authority.read_bytes()).hexdigest()}]}
    decision_path, config_path = materials / "decision.json", materials / "config.json"
    decision_path.write_bytes(canonical(decision))
    config_path.write_bytes(canonical(config))
    verify = {**vault_request, "stage_id": "package-verify", "allow_write": False,
        "transaction_stage_manifest_path": str(manifest.parent / "workflow-stages/package-apply/stage-manifest.json"),
        "decision_relative_paths": ["review/decision.json", "review/config.json", "review/authority.txt", "review/approval.txt"]}
    invoke("verify", verify)
    return {"manifest": manifest, "policy": paths["policy"], "decision": decision,
        "request": {"schema_version": "1.0", "manifest_path": str(manifest), "stage_id": "workflow-package-submit",
            "bundle_stage_manifest_path": str(bundle_stage),
            "review_vault_verify_stage_manifest_path": str(manifest.parent / "workflow-stages/package-verify/stage-manifest.json"),
            "decision_path": str(decision_path), "reviewer_config_path": str(config_path), "allow_controlled_test": True}}
