"""Public behavior of goldset export, freeze and evaluate commands."""

from __future__ import annotations

import os
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "goldset.py"


class GoldsetCliTests(unittest.TestCase):
    def invoke(self, args: list[str], expected: int) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "scripts"), env.get("PYTHONPATH", "")])
        result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), *args], cwd=ROOT,
            capture_output=True, text=True, encoding="utf-8", env=env, check=False)
        evidence_dir = os.environ.get("ESA_TEST_EVIDENCE_DIR")
        if evidence_dir:
            with (Path(evidence_dir) / "cli-observations.log").open("a", encoding="utf-8") as stream:
                stream.write(f"COMMAND: python -X utf8 scripts/goldset.py {' '.join(args)}\nEXIT: {result.returncode}\n")
                stream.write(f"STDOUT:\n{result.stdout}STDERR:\n{result.stderr}\n")
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def test_help_lists_the_three_public_stages(self) -> None:
        result = self.invoke(["--help"], 0)
        self.assertIn("export", result.stdout)
        self.assertIn("freeze", result.stdout)
        self.assertIn("evaluate", result.stdout)

    def test_invalid_request_is_rejected_as_structured_json(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            request = Path(temporary) / "request.json"
            request.write_text("{}\n", encoding="utf-8")
            result = self.invoke(["export", "--request", str(request)], 3)
            self.assertEqual(json.loads(result.stdout)["status"], "rejected")


