"""Evidence-preserving public workflow driver for synthetic integration fixtures."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


def canonical(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def node(node_id: str, kind: str, request: dict, *, depends: tuple[str, ...] = (), refs: tuple[dict, ...] = ()) -> dict:
    return {"node_id": node_id, "command_kind": kind, "depends_on": list(depends),
            "request": request, "input_refs": list(refs)}


def ref(field: str, node_id: str, output: str = "stage-manifest.json") -> dict:
    return {"target_field": "/" + field, "node_id": node_id, "output_name": output}


@dataclass
class Scenario:
    root: Path
    label: str
    lang: str
    job_id: str
    source_pdf: Path
    source_sha256: str
    observations: list[dict] = field(default_factory=list)

    @property
    def job_root(self) -> Path:
        return self.root / "jobs"

    @property
    def policy_path(self) -> Path:
        return self.root / "policy.json"

    @property
    def manifest_path(self) -> Path:
        return self.job_root / self.job_id / "manifest.json"

    @property
    def vault_root(self) -> Path:
        return self.root / "vaults" / self.label

    @property
    def assets_dir(self) -> Path:
        return self.root / "generated" / self.label

    def stage(self, name: str) -> str:
        value = self.label + "-" + name
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", value):
            raise ValueError("Fixture stage/run identifier must be a safe component.")
        return value

    def store_bytes(self, name: str, data: bytes) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
            raise ValueError("Fixture filename must be one safe component.")
        target = self.assets_dir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if target.read_bytes() != data:
                raise AssertionError(f"Preserve the earlier fixture file; use a new name: {target}")
        else:
            target.write_bytes(data)
        return target

    def store(self, name: str, value: Any) -> Path:
        return self.store_bytes(name, canonical(value))

    def request(self, stage_name: str, **fields: Any) -> dict:
        return {"schema_version": "1.0", "manifest_path": str(self.manifest_path),
                "stage_id": self.stage(stage_name), **fields}

    def phase(self, name: str, nodes: list[dict], *, cache_mode: str = "off",
              expected_exit: int = 0, expected_status: str = "complete") -> tuple[Path, dict]:
        request = {"schema_version": "1.0", "run_id": self.stage(name), "job_root": str(self.job_root),
                   "policy_path": str(self.policy_path), "cache_mode": cache_mode, "nodes": nodes}
        if self.manifest_path.is_file():
            request["manifest_path"] = str(self.manifest_path)
        request_path = self.store(name + "-workflow.json", request)
        self.invoke("plan", request_path)
        return request_path, self.invoke("run", request_path, expected_exit=expected_exit, expected_status=expected_status)

    def invoke(self, command: str, request_path: Path, *, expected_exit: int = 0,
               expected_status: str = "complete", through: str | None = None) -> dict:
        argv = [sys.executable, "-X", "utf8", str(ROOT / "scripts/workflow.py"),
                command, "--request", str(request_path)]
        if through is not None:
            argv.extend(["--through", through])
        started = time.monotonic()
        result = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False)
        elapsed = round(time.monotonic() - started, 6)
        sequence = len(self.observations) + 1
        observation = {"sequence": sequence, "scenario": self.label, "argv": argv,
            "request_path": str(request_path), "request_sha256": digest(request_path),
            "exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr,
            "machine_elapsed_seconds": elapsed, "evidence_kind": "test_only"}
        observation_path = self.root / "observations" / f"{sequence:04d}-{self.label}-{command}.json"
        observation_path.parent.mkdir(parents=True, exist_ok=True)
        observation_path.write_bytes(canonical(observation))
        self.observations.append({"path": str(observation_path), "sha256": digest(observation_path)})
        try:
            response = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise AssertionError(f"Invalid workflow response; preserved at {observation_path}") from error
        if result.returncode != expected_exit or response.get("status") != expected_status:
            raise AssertionError(f"Unexpected workflow {command}: {response}; evidence: {observation_path}")
        return response

    def output(self, response: dict, node_id: str, name: str = "stage-manifest.json") -> Path:
        selected = next(item for item in response["nodes"] if item["node_id"] == node_id)
        path = Path(selected["output_paths"][name])
        if not path.is_file():
            raise AssertionError(f"Workflow output is not a committed file: {path}")
        return path


def prepare_scenarios(root: Path) -> list[Scenario]:
    """Create owned PDFs and policy; no component stages are generated here."""
    from tests.workflow_fixtures import text_pdf_pages
    from tests.test_goldset_cli import unicode_cjk_pdf_pages

    root = root.resolve()
    if any(root.iterdir()):
        raise ValueError("The retained scenario directory must be empty; earlier evidence is never deleted.")
    (root / "jobs").mkdir()
    observations: list[dict] = []
    scenarios = []
    contents = [
        ("foreign", "en", text_pdf_pages([["1 Scope", "If oxygen is present, pressure shall not exceed 5 bar.",
                                          "Materials shall resist oxygen ignition."]])),
        ("chinese", "zh", unicode_cjk_pdf_pages([["1 范围。氧气存在时，压力不得超过5 bar。材料应耐氧燃烧。"]])),
    ]
    for label, lang, data in contents:
        source_dir = root / "inputs" / label
        source_dir.mkdir(parents=True)
        source = source_dir / "synthetic-standard.pdf"
        source.write_bytes(data)
        scenario = Scenario(root, label, lang, "SYNTH-" + lang.upper(), source, digest(source), observations)
        scenario.vault_root.mkdir(parents=True)
        scenario.assets_dir.mkdir(parents=True)
        scenarios.append(scenario)
    (root / "policy.json").write_bytes(canonical({"schema_version": "1.0", "job_roots": [str(root / "jobs")],
        "review_vault_roots": [str(scenario.vault_root) for scenario in scenarios],
        "production_roots": [str(root / "production")]}))
    return scenarios
