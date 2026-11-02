"""The same workflow interface completes independent foreign and Chinese jobs."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from tests.workflow_full_driver import digest, read
from tests.workflow_full_harness import run_pair


class WorkflowFullCliTests(unittest.TestCase):
    def test_two_original_pdfs_reach_retained_review_vaults_and_reports(self) -> None:
        with tempfile.TemporaryDirectory(prefix="esa-full-") as directory:
            root = Path(directory)
            summary = run_pair(root)
            self.assertEqual(summary["status"], "complete")
            self.assertTrue(summary["test_only"])
            scenarios = summary["scenarios"]
            self.assertEqual({item["source_lang"] for item in scenarios}, {"en", "zh"})
            self.assertEqual(len({item["manifest_path"] for item in scenarios}), 2)
            self.assertEqual(len({item["vault_root"] for item in scenarios}), 2)
            for item in scenarios:
                self.assertEqual(digest(Path(item["source_path"])), item["source_sha256"])
                self.assertTrue(item["vault_files"])
                for artifact in item["vault_files"]:
                    self.assertEqual(digest(Path(artifact["path"])), artifact["sha256"])
                review = item["review"]
                submission_dir = Path(review["package_submit_stage"]).parent
                submission = read(submission_dir / "submission.json")
                self.assertEqual(submission["status"], "accepted")
                self.assertTrue(submission["test_only"])
                self.assertEqual(read(submission_dir / "ledger.json")["events"], [submission])
                self.assertEqual(len(read(Path(review["review_queue_path"]))["pending_item_ids"]), 1)
                inherited = read(Path(review["inherited_evidence_path"]))["items"]
                self.assertEqual(len(inherited), 1)
                for inherited_key, original_key in (("original_reviewer_id", "reviewer_id"),
                        ("original_submitted_at", "submitted_at"), ("original_scope_items", "scope_items"),
                        ("approval_evidence", "approval_evidence")):
                    self.assertEqual(inherited[0][inherited_key], submission[original_key])
                auxiliary = item["auxiliary"]
                self.assertEqual(auxiliary["activity_report"]["report"]["status"], "insufficient_evidence")
                self.assertEqual(auxiliary["goldset"]["evaluation"]["status"], "scored")
                self.assertTrue(auxiliary["goldset"]["evaluation"]["test_only"])
            foreign = next(item for item in scenarios if item["source_lang"] == "en")
            chinese = next(item for item in scenarios if item["source_lang"] == "zh")
            self.assertIsNotNone(foreign["core"]["translation_stage"])
            self.assertIsNone(chinese["core"]["translation_stage"])
            statuses = []
            for observation in summary["observations"]:
                path = Path(observation["path"])
                self.assertEqual(digest(path), observation["sha256"])
                record = read(path)
                statuses.append(json.loads(record["stdout"])["status"])
                self.assertEqual(record["evidence_kind"], "test_only")
            self.assertIn("waiting_model", statuses)
            self.assertIn("waiting_human", statuses)
            index_path = Path(summary["artifact_index_path"])
            self.assertEqual(digest(index_path), summary["artifact_index_sha256"])
            for artifact in read(index_path)["artifacts"]:
                self.assertEqual(digest(root / artifact["relative_path"]), artifact["sha256"])


if __name__ == "__main__":
    unittest.main()
