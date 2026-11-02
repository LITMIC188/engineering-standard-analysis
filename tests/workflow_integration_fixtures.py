"""Test-owned helpers for public workflow integration tests."""

from __future__ import annotations

import json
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
