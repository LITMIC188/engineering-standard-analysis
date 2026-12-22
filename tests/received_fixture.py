"""One frozen, received delivery prepared through real registration and history CLIs."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys

from tests.test_job_preflight_cli import JobPreflightCliTests

ROOT = Path(__file__).resolve().parents[1]


def put(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def ref(path):
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def cli(script, *commands, expected=0):
    proc = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / script), *map(str, commands)],
                          capture_output=True, encoding="utf-8")
    if proc.returncode != expected:
        raise AssertionError(proc.stdout + proc.stderr)


def make_received_fixture(root, *, quote="The sample.", extra_file=False, source_overrides=None):
    source, jobs, registration, _ = JobPreflightCliTests().prepare(root)
    vault = root / "review"
    scope = "draft/example"
    note_path = scope + "/04_要求/R1.md"
    note = vault / note_path
    note.parent.mkdir(parents=True)
    note.write_text("A preserved note.\n", encoding="utf-8")
    policy = root / "policy.json"
    put(policy, dict(json.loads(policy.read_bytes()), review_vault_roots=[str(vault)]))
    cli("job_preflight.py", "register", "--request", registration)
    manifest = jobs / "JOB-001" / "manifest.json"
    info = json.loads(manifest.read_bytes())
    sha = info["source_sha256"]
    kind = {"standard_id": info["standard_id"], "edition": info["edition"]}
    origin = {"sha256": sha, "pdf_page": 1}
    overrides = source_overrides or {}
    clauses = put(root / "clauses.json", dict(kind, source={"sha256": sha}, blocks=[
        {"block_id": "B1", "original_text": "The sample.", "source": origin | overrides.get("block", {})}]))
    row = {"requirement_id": "R1", "block_id": "B1", "clause_id": "1", "review_status": "draft",
           "requirement_level": "mandatory", "source": origin | overrides.get("row", {}), "summary": "Example",
           "source_spans": [{"sequence": 1, "source": origin | overrides.get("span", {}), "quote": quote}]}
    matrix = put(root / "matrix.json", dict(kind, requirements=[row]))
    opinion = put(root / "opinion.json", {"fact_id": "meaning", "project_answer": "example only"})
    files = {note_path: ref(note)["sha256"]}
    version = hashlib.sha256(json.dumps(files, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    packet = put(root / "scope.json", {"package_id":"EX-01", "standard":kind["standard_id"], "edition":kind["edition"],
        "scope":scope, "source_sha256":sha, "requirements":1, "file_count":1, "package_version_sha256":version,
        "files_sha256":files, "existing_project_decisions":[], "source_evidence":[ref(matrix)]})
    locator = put(root / "locations.json", {"packages":[{"draft_id":"EX-01", "draft_version":version,
        "source_sha256":sha,"inputs":[ref(packet),ref(matrix),ref(clauses)],"draft_requirements":1,"frozen_spans_verified":1,
        "requirements":[{"requirement_id":"R1","clause":"1","note":note_path,"note_sha256":files[note_path],
          "spans":[{"sequence":1,"page":1,"frozen_block_id":"B1","frozen_start":0,"frozen_end":11,
                    "quote_sha256":hashlib.sha256(b"The sample.").hexdigest()}]}]}]})
    receipt = put(root / "receipt.json", {"record_type":"project_draft_delivery_receipt","packages":[
        {"package_id":"EX-01","standard":kind["standard_id"],"edition":kind["edition"],"scope":scope,
         "package_version_sha256":version,"draft_requirement_count":1,"verified_provenance_files":1,
         "receipt_decision":"draft_delivery_received_with_reservations"}]})
    batch = put(root / "batch.json", dict(kind,schema_version="1.0",batch_id="EX-HISTORY",source_sha256=sha,
        source_evidence=ref(source),counts={"translation_blocks":0,"requirements":1},
        batch_acceptance={"status":"pending","evidence":[ref(receipt),ref(packet)]},
        machine_check={"status":"pending","evidence":[ref(locator)]},professional_review={"status":"not_signed","evidence":[]},
        open_facts=[{"fact_id":"meaning","text":"Scoped project meaning", "evidence":ref(opinion)}]))
    mapping = put(root / "mapping.json", {"schema_version":"1.0","batch_id":"EX-HISTORY","open_fact_mappings":[
        {"fact_id":"meaning","disposition":"resolved_by_follow_up","follow_up_evidence":[ref(opinion)]}]})
    hist_req = put(root / "history-request.json", {"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"source-history",
        "batch_path":str(batch),"mapping_path":str(mapping),"source_sha256":sha,"input_kind":"synthetic",
        "evidence_kind":"test_only","allow_controlled_test":True})
    cli("historical_import.py","import","--request",hist_req,expected=2)
    history = manifest.parent / "workflow-stages/source-history/stage-manifest.json"
    request = put(root / "request-received.json", {"schema_version":"1.0","manifest_path":str(manifest),
        "stage_id":"received-01","history_stage_manifest_path":str(history),"evidence_root":str(root),
        "review_vault_root":str(vault),"scope_manifest_path":str(packet),"receipt_path":str(receipt),
        "locator_report_path":str(locator),"requirements_path":str(matrix),"clauses_path":str(clauses),
        "allow_controlled_test":True})
    if extra_file:
        (note.parent / "unexpected.md").write_text("extra",encoding="utf-8")
    return request, {"manifest":manifest,"policy":policy,"vault":vault,"source_note":note,"source_pdf":source,
        "matrix":matrix,"clauses":clauses,"packet":packet,"locator":locator,"opinion":opinion,
        "stage":manifest.parent / "workflow-stages/received-01/stage-manifest.json"}
