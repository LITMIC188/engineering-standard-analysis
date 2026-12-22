"""Review a frozen delivery through the public audit-bundle and Vault interfaces."""

import json
import contextlib
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tests.received_fixture import make_received_fixture, put


ROOT = Path(__file__).resolve().parents[1]


def invoke(script, command, request):
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(ROOT / "scripts" / script), command,
         "--request", str(request)],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
    )


class ReceivedBundleCliTests(unittest.TestCase):
    def test_received_entry_rejects_an_unbound_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            request = Path(directory) / "request.json"
            request.write_text('{"schema_version":"1.0","files":["loose.md"]}', encoding="utf-8")
            result = invoke("audit_bundle.py", "render-received", request)
            self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)["code"], "invalid_request_schema")

    def test_received_version_and_real_cli_root_protocol_reach_a_verified_transaction(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        import review_vault
        from audit_bundle import load_bundle_stage
        from workflow_contract import WorkflowError

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            request, paths = make_received_fixture(root)
            rendered = invoke("audit_bundle.py", "render-received", request)
            self.assertEqual(rendered.returncode, 0, rendered.stderr + rendered.stdout)
            with self.assertRaises(WorkflowError):
                load_bundle_stage(paths["stage"])
            checked = load_bundle_stage(paths["stage"], allow_controlled_test=True)
            self.assertEqual(checked["bundle"]["origin"], "received_frozen_delivery")
            self.assertFalse(checked["bundle"]["professional_approval"])
            self.assertEqual(checked["packages"][0]["items"][0]["spans"][0]["end"], 11)
            self.assertTrue(checked["test_only"])
            self.assertEqual(json.loads(invoke("audit_bundle.py", "render-received", request).stdout)["code"], "idempotent")

            def external_cli(arguments, **kwargs):
                if arguments[-1] == "help":
                    value = "read vault info"
                elif arguments[-1] == "info":
                    value = 'Error: Command "info" not found.'
                elif arguments[-2:] == ["vault", "info=path"]:
                    value = str(paths["vault"])
                else:
                    value = (paths["vault"] / arguments[-1].removeprefix("path=")).read_bytes()
                return SimpleNamespace(returncode=0, stdout=value, stderr="")

            transaction = paths["manifest"].parent / "workflow-stages/apply/stage-manifest.json"
            for command in ("plan", "apply", "verify"):
                data = {"schema_version": "1.0", "stage_id": command, "manifest_path": str(paths["manifest"]),
                        "bundle_stage_manifest_path": str(paths["stage"]), "policy_path": str(paths["policy"]),
                        "review_vault_root": str(paths["vault"]), "target_scope": "received/current",
                        "vault_name": "review", "allow_write": command == "apply", "allow_controlled_test": True}
                if command == "verify":
                    data["transaction_stage_manifest_path"] = str(transaction)
                req = put(root / (command + ".json"), data)
                log = io.StringIO()
                with patch.object(review_vault.subprocess, "run", side_effect=external_cli), contextlib.redirect_stdout(log):
                    result = review_vault.main([command, "--request", str(req)])
                self.assertEqual(result, 0, log.getvalue())
            verified = review_vault.load_review_vault_verify_stage(
                transaction.parent.parent / "verify/stage-manifest.json", allow_controlled_test=True)
            self.assertEqual(verified["report"]["status"], "complete")

    def test_tampered_source_scope_and_opinion_are_refused_when_consumed(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        from audit_bundle import load_bundle_stage
        from job_contract import ContractError

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            request, paths = make_received_fixture(root)
            result = invoke("audit_bundle.py", "render-received", request)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            for name in ("source_pdf", "source_note", "opinion", "matrix", "clauses", "packet", "locator"):
                with self.subTest(changed=name):
                    original = paths[name].read_bytes()
                    paths[name].write_bytes(original + b" ")
                    try:
                        with self.assertRaises(ContractError):
                            load_bundle_stage(paths["stage"], allow_controlled_test=True)
                    finally:
                        paths[name].write_bytes(original)
            (paths["source_note"].parent / "extra.md").write_text("new scope", encoding="utf-8")
            with self.assertRaises(ContractError):
                load_bundle_stage(paths["stage"], allow_controlled_test=True)

    def test_even_a_coherently_hashed_wrong_quote_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            request, paths = make_received_fixture(Path(directory).resolve(), quote="Other text.")
            result = invoke("audit_bundle.py", "render-received", request)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout)["code"], "received_span_mismatch")
            self.assertFalse(paths["stage"].exists())

    def test_contradictory_source_identity_is_refused_even_when_evidence_hashes_match(self):
        for layer in ("row", "span", "block"):
            for field in ("standard_id", "edition"):
                with self.subTest(layer=layer, field=field), tempfile.TemporaryDirectory() as directory:
                    request, paths = make_received_fixture(
                        Path(directory).resolve(), source_overrides={layer: {field: "different"}})
                    result = invoke("audit_bundle.py", "render-received", request)
                    self.assertEqual(json.loads(result.stdout)["code"], "received_span_mismatch")
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(paths["stage"].exists())
