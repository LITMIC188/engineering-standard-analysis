"""Regression coverage for source mutation isolation between workflow jobs."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from uuid import uuid4

from tests.workflow_fixtures import text_pdf_pages


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "workflow.py"


class WorkflowIsolationCliTests(unittest.TestCase):
    def temporary_root(self) -> Path:
        root = ROOT / f".workflow-isolation-{uuid4().hex}"
        root.mkdir()
        self.addCleanup(shutil.rmtree, root)
        return root

    def invoke(self, command: str, request: Path, expected: int) -> dict:
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(CLI), command, "--request", str(request)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def make_job_request(self, root: Path, suffix: str) -> tuple[Path, Path, Path]:
        source_dir = root / "inputs" / suffix
        source_dir.mkdir(parents=True)
        source = source_dir / "source.pdf"
        source.write_bytes(text_pdf_pages([[f"1 Scope {suffix}", f"Synthetic source {suffix}."]]))
        jobs = root / "jobs"
        jobs.mkdir(exist_ok=True)
        policy = root / "policy.json"
        if not policy.exists():
            policy.write_text(json.dumps({
                "schema_version": "1.0", "job_roots": [str(jobs)],
                "review_vault_roots": [], "production_roots": [str(root / "production")],
            }), encoding="utf-8")
        job_id = f"ISO-{suffix}"
        request = {
            "schema_version": "1.0", "run_id": f"run-{suffix}", "job_root": str(jobs),
            "policy_path": str(policy), "cache_mode": "off",
            "nodes": [
                {"node_id": "register", "command_kind": "register_pdf", "depends_on": [],
                 "request": {"schema_version": "1.0", "job_id": job_id,
                     "standard_id": f"SYNTH-{suffix}", "edition": "2026-test",
                     "source_pdf": str(source), "job_root": str(jobs), "policy_path": str(policy)},
                 "input_refs": []},
                {"node_id": "extract", "command_kind": "source_text", "depends_on": ["register"],
                 "request": {"schema_version": "1.0", "stage_id": f"text-{suffix}",
                     "source_lang": "en", "input_kind": "synthetic"},
                 "input_refs": [{"target_field": "/manifest_path", "node_id": "register",
                     "output_name": "manifest.json"}]},
            ],
        }
        request_path = root / f"workflow-{suffix}.json"
        request_path.write_text(json.dumps(request), encoding="utf-8")
        return request_path, source, jobs / job_id / "source-stages" / f"text-{suffix}"

    def test_source_mutation_stales_only_its_own_completed_job(self) -> None:
        root = self.temporary_root()
        request_a, source_a, stage_a = self.make_job_request(root, "A")
        request_b, source_b, stage_b = self.make_job_request(root, "B")

        for request in (request_a, request_b):
            self.assertEqual(self.invoke("plan", request, 0)["status"], "complete")
            self.assertEqual(self.invoke("run", request, 0)["status"], "complete")

        run_a = root / "jobs" / "workflow-runs" / "run-A" / "run-manifest.json"
        run_b = root / "jobs" / "workflow-runs" / "run-B" / "run-manifest.json"
        saved_b = {path.relative_to(stage_b): path.read_bytes() for path in stage_b.rglob("*") if path.is_file()}
        b_attempts = {node["node_id"]: node["attempt"] for node in json.loads(run_b.read_text(encoding="utf-8"))["nodes"]}
        source_a.write_bytes(text_pdf_pages([["1 Scope A", "Changed after completion."]]))

        status_a = self.invoke("status", request_a, 4)
        resumed_a = self.invoke("resume", request_a, 4)
        self.assertEqual(status_a["status"], "stale")
        self.assertEqual(resumed_a["status"], "stale")
        self.assertIn("stale", [node["status"] for node in resumed_a["nodes"]])

        status_b = self.invoke("status", request_b, 0)
        resumed_b = self.invoke("resume", request_b, 0)
        self.assertEqual(status_b["status"], "complete")
        self.assertEqual(resumed_b["status"], "complete")
        self.assertEqual({path.relative_to(stage_b): path.read_bytes() for path in stage_b.rglob("*") if path.is_file()}, saved_b)
        after_b = json.loads(run_b.read_text(encoding="utf-8"))
        self.assertEqual({node["node_id"]: node["attempt"] for node in after_b["nodes"]}, b_attempts)
        self.assertTrue(stage_a.joinpath("stage-manifest.json").is_file())
        self.assertEqual(hashlib.sha256(source_b.read_bytes()).hexdigest(),
            json.loads((root / "jobs" / "ISO-B" / "manifest.json").read_text(encoding="utf-8"))["source_sha256"])


if __name__ == "__main__":
    unittest.main()
