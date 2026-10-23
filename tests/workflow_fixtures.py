"""Reusable synthetic workflow fixtures built only through public CLIs."""

from __future__ import annotations

import hashlib
import json
import hashlib
from pathlib import Path
import subprocess
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


def text_pdf_pages(pages: list[list[str]]) -> bytes:
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>"]
    page_ids = [3 + index * 2 for index in range(len(pages))]
    font_id = 3 + len(pages) * 2
    objects.append(f"<< /Type /Pages /Kids [{' '.join(f'{page_id} 0 R' for page_id in page_ids)}] /Count {len(pages)} >>".encode("ascii"))
    for index, lines in enumerate(pages):
        page_id = 3 + index * 2
        content_id = page_id + 1
        escaped = [line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for line in lines]
        stream = ("BT /F1 12 Tf 30 80 Td " + " 0 -18 Td ".join(f"({line}) Tj" for line in escaped) + " ET").encode("ascii")
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {content_id} 0 R >>".encode("ascii"))
        objects.append(b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, value in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n".encode("ascii") + value + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets[1:]:
        pdf.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    pdf.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    return bytes(pdf)


def text_pdf(lines: list[str]) -> bytes:
    return text_pdf_pages([lines])


def _cli(script: str, *args: str) -> dict[str, Any]:
    result = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / script), *args],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False)
    if result.returncode != 0:
        raise AssertionError(f"{script} exited {result.returncode}: {result.stdout}\n{result.stderr}")
    return json.loads(result.stdout)


def _canonical(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def prepare_ready_source(root: Path, *, source_lang: str = "en",
                         source_pages: list[list[str]] | None = None) -> tuple[Path, Path, Path, dict[str, Any]]:
    from tests.test_job_preflight_cli import JobPreflightCliTests

    source, jobs, preflight_request, _ = JobPreflightCliTests().prepare(root)
    original_pdf = text_pdf_pages(source_pages or [["Pressure >= 5 bar; H2O; P=5."]])
    source.write_bytes(original_pdf)
    _cli("job_preflight.py", "register", "--request", str(preflight_request))
    manifest = jobs / "JOB-001" / "manifest.json"
    text_request = root / "source-text-request.json"
    text_request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": "text-001", "source_lang": source_lang, "input_kind": "synthetic"}), encoding="utf-8")
    _cli("source_text.py", "--request", str(text_request))
    candidate_dir = manifest.parent / "source-stages" / "text-001"
    candidate_path = candidate_dir / "stage-manifest.json"
    candidate = json.loads((candidate_dir / "candidates.json").read_text(encoding="utf-8"))
    page_items = [{"item_id": "I-" + hashlib.sha256(f"page-{page['pdf_page']}".encode()).hexdigest()[:20],
        "kind": "pages", "label": f"Page {page['pdf_page']}",
        "source": {"sha256": candidate["source"]["sha256"], "pdf_page": page["pdf_page"],
                   "block_ids": page["block_ids"]},
        "status": "candidate", "evidence_refs": [f"page:{page['pdf_page']}"]} for page in candidate["pages"]]
    domains: dict[str, Any] = {key: {"status": "empty", "items": []} for key in
        ("pages", "chapters", "normative_annexes", "tables", "figures", "references")}
    domains["pages"] = {"status": "candidate", "items": page_items}
    inventory = {"schema_version": "1.0", "job_id": candidate["job_id"],
        "input_identity": candidate["input_identity"], "standard_id": candidate["standard_id"],
        "edition": candidate["edition"], "source_sha256": candidate["source"]["sha256"], "domains": domains}
    expected_path = root / "expected-inventory.json"
    expected_path.write_text(json.dumps(inventory, ensure_ascii=False), encoding="utf-8")
    risk_path = root / "risk-map.json"
    risk_path.write_text(json.dumps({"schema_version": "1.0", "source_sha256": candidate["source"]["sha256"],
        "blocks": [{"block_id": block["block_id"], "risk_tier": "ordinary", "rationale": "synthetic test source"}
                   for block in candidate["blocks"]]}), encoding="utf-8")
    review_request = root / "source-review-request.json"
    review_request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": "review-001", "candidate_stage_manifest_path": str(candidate_path),
        "expected_inventory_path": str(expected_path), "risk_map_path": str(risk_path)}), encoding="utf-8")
    _cli("source_review.py", "--request", str(review_request))
    review_path = manifest.parent / "source-stages" / "review-001" / "stage-manifest.json"
    advance_request = root / "source-advance-request.json"
    advance_request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": "advance-001", "candidate_stage_manifest_path": str(candidate_path),
        "review_stage_manifest_path": str(review_path), "allow_controlled_test": True}), encoding="utf-8")
    _cli("source_advance.py", "advance", "--request", str(advance_request))
    advance_path = manifest.parent / "source-stages" / "advance-001" / "stage-manifest.json"
    return manifest, candidate_path, advance_path, candidate


def import_controlled_translation(root: Path, manifest: Path, candidate: Path, advance: Path,
                                   block: dict[str, Any], translation: str, *, suffix: str = "001") -> Path:
    """Create one authentic controlled #7 task/import stage through its public CLI."""
    export_request = root / f"translation-export-request-{suffix}.json"
    export_request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": f"translation-export-{suffix}", "source_advance_manifest_path": str(advance),
        "candidate_stage_manifest_path": str(candidate), "block_ids": [block["block_id"]],
        "task_id": f"translation-fixture-{suffix}", "context_block_ids": [], "task_kind": "translation",
        "expected_producer": {"model": "gpt-6.1-sol", "effort": "high", "role": "translator"},
        "allow_controlled_test": True}), encoding="utf-8")
    _cli("workflow_task.py", "export", "--request", str(export_request))
    task_dir = manifest.parent / "workflow-stages" / f"translation-export-{suffix}"
    task = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
    result_value = {"block_id": block["block_id"], "translation": translation}
    result_hash = hashlib.sha256(_canonical(result_value)).hexdigest()
    task_ref = f"codex-agent:issue8-controlled-fixture-{suffix}"
    raw_value = {"task_ref": task_ref, "turn_or_call_id": f"issue8-fixture-call-{suffix}", "model": "gpt-6.1-sol",
        "effort": "high", "task_id": task["task_id"], "task_kind": "translation",
        "request_sha256": task["request_sha256"], "result_content_sha256": result_hash, "evidence_kind": "test_only"}
    raw_path = root / f"translation-fixture-record-{suffix}.json"
    raw_path.write_bytes(_canonical(raw_value))
    trace_value = {"schema_version": "1.0", "capture_method": "codex_subagent_tool", "task_ref": task_ref,
        "turn_or_call_id": raw_value["turn_or_call_id"], "captured_at": "2026-10-23T00:00:00Z",
        "model": "gpt-6.1-sol", "effort": "high", "task_id": task["task_id"], "task_kind": "translation",
        "request_sha256": task["request_sha256"], "result_content_sha256": result_hash, "evidence_kind": "test_only",
        "raw_record": {"path": str(raw_path), "sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest()}}
    trace_path = root / f"translation-fixture-trace-{suffix}.json"
    trace_path.write_bytes(_canonical(trace_value))
    result_path = root / f"translation-result-{suffix}.json"
    result_path.write_bytes(_canonical({"schema_version": "1.0", "task_id": task["task_id"],
        "task_kind": "translation", "request_sha256": task["request_sha256"], "input_sha256": task["input_sha256"],
        "producer": {"execution_kind": "controlled_test", "model": "gpt-6.1-sol", "effort": "high", "task_ref": task_ref},
        "result": result_value, "evidence_refs": [{"kind": "codex_task_trace", "path": str(trace_path),
            "sha256": hashlib.sha256(trace_path.read_bytes()).hexdigest()}]}))
    import_request = root / f"translation-import-request-{suffix}.json"
    import_request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": f"translation-import-{suffix}", "task_stage_manifest_path": str(task_dir / "stage-manifest.json"),
        "result_path": str(result_path), "attempt_id": f"issue8-attempt-{suffix}", "allow_controlled_test": True}), encoding="utf-8")
    _cli("workflow_task.py", "import", "--request", str(import_request))
    return manifest.parent / "workflow-stages" / f"translation-import-{suffix}" / "stage-manifest.json"
