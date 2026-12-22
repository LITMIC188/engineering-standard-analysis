"""Stage a received delivery with its historical evidence for a fresh package review."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import quote

from job_contract import canonical_json, hash_file, is_link_or_reparse, load_json, resolve_local_path, sha256_bytes, validate_policy
from obsidian_render import AdapterError, safe_relative
from quality_control import assert_quality_consumable
from received_spans import validate_received_items
from workflow_contract import (WorkflowError, build_workflow_stage_record, commit_workflow_stage,
                               load_workflow_request, resolve_workflow_stage_directory,
                               validate_workflow_job, validate_workflow_stage)


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise WorkflowError("received_evidence_mismatch", message)


def _path(raw: str) -> Path:
    return resolve_local_path(raw, require_exists=True)


def _relative(raw: str):
    try:
        return safe_relative(raw)
    except AdapterError as exc:
        raise WorkflowError("received_path_invalid", "Unsafe received evidence path.") from exc


def _bound(root: Path, ref: dict[str, str]) -> Path:
    raw = Path(ref["path"])
    if not raw.is_absolute():
        raw = root / _relative(ref["path"].replace("\\", "/"))
    path = _path(str(raw))
    _check(path.is_relative_to(root) and hash_file(path) == ref["sha256"], "Evidence path or digest differs.")
    return path


def _pinned(path: Path, refs: list[dict[str, str]], root: Path) -> None:
    digest = hash_file(path)
    _check(any(ref["sha256"] == digest and _bound(root, ref) == path for ref in refs),
           "An input was not included in the recorded evidence.")


def _single(rows: list[dict[str, Any]], field: str, value: Any) -> dict[str, Any]:
    selected = [row for row in rows if row[field] == value]
    _check(len(selected) == 1, "Expected exactly one record for the received version.")
    return selected[0]


def _scope_bytes(vault: Path, scope: str, hashes: dict[str, str]) -> dict[str, bytes]:
    folder = _path(str(vault / _relative(scope)))
    nodes = list(folder.rglob("*"))
    _check(all(not is_link_or_reparse(p) for p in nodes), "A received entry is linked outside its original scope.")
    names = {p.relative_to(vault).as_posix() for p in nodes if not p.is_dir()}
    _check(names == set(hashes) and bool(names), "The received file set has changed.")
    _check(len({name.casefold() for name in names}) == len(names), "Received paths collide.")
    outputs = {}
    for name, digest in sorted(hashes.items()):
        path = _path(str(vault / _relative(name)))
        _check(path.is_relative_to(folder) and path.is_file(), "A received file is outside scope.")
        data = path.read_bytes()
        _check(sha256_bytes(data) == digest, "A received file differs from its approved scope manifest.")
        outputs["staging/" + name] = data
    return outputs


def _history(request: dict[str, Any], job: dict[str, Any], root: Path, allow_test: bool) -> tuple:
    path = _path(request["history_stage_manifest_path"])
    stage = validate_workflow_stage(path, expected_stage_type="historical_import", allow_controlled_test=allow_test)
    _check(stage["job"]["manifest_path"] == job["manifest_path"], "Historical evidence belongs to a different job.")
    roles = {entry["role"]: _path(entry["path"]) for entry in stage["manifest"]["inputs"]}
    original = load_workflow_request(roles["request"], "historical_import_request")
    _check(sha256_bytes(canonical_json(original)) == stage["manifest"]["request_sha256"]
           and _path(original["batch_path"]) == roles["batch"] and _path(original["mapping_path"]) == roles["mapping"]
           and _path(original["manifest_path"]) == job["manifest_path"], "Historical request does not match this job.")
    kind = original["input_kind"]
    synthetic = kind == "synthetic"
    if synthetic and not (allow_test and request["allow_controlled_test"] and original["allow_controlled_test"]):
        raise WorkflowError("controlled_test_forbidden", "Synthetic evidence requires independent authorization.")
    _check((synthetic and original["evidence_kind"] == "test_only") or
           (kind == "user_provided" and original["evidence_kind"] == "actual" and not request["allow_controlled_test"]),
           "Historical evidence class differs.")
    unresolved = load_json(stage["output_paths"]["unresolved.json"])
    _check(not any(unresolved[name] for name in ("missing_evidence", "mapping_conflicts", "evidence_gaps")),
           "The historical evidence chain is incomplete.")
    batch = load_workflow_request(roles["batch"], "historical_batch")
    mapping = load_workflow_request(roles["mapping"], "historical_mapping")
    registered = job["manifest"]
    _check(all(batch[k] == registered[k] for k in ("standard_id", "edition", "source_sha256"))
           and original["source_sha256"] == batch["source_sha256"] == batch["source_evidence"]["sha256"]
           and _path(batch["source_evidence"]["path"]) == _path(registered["source_pdf"])
           and mapping["batch_id"] == batch["batch_id"], "Historical source or batch identity differs.")
    evidence = set(roles.values())
    opinions: set[Path] = set()
    known = {item["fact_id"] for item in batch["open_facts"]}
    for mapping_row in mapping["open_fact_mappings"]:
        _check(mapping_row["fact_id"] in known, "Unknown historical fact.")
        if mapping_row["disposition"] == "resolved_by_follow_up":
            _check(bool(mapping_row["follow_up_evidence"]), "An engineering answer has no recorded evidence.")
            for ref in mapping_row["follow_up_evidence"]:
                p = _bound(root, ref)
                _check(p in evidence, "Historical follow-up is not bound to the stage.")
                opinions.add(p)
    answers = [entry for entry in mapping["open_fact_mappings"] if entry["disposition"] == "resolved_by_follow_up"]
    return path, batch, kind, opinions, answers


def _derive(request: dict[str, Any], job: dict[str, Any], *, allow_test: bool, epoch: str) -> tuple:
    registered = job["manifest"]
    root, vault = _path(request["evidence_root"]), _path(request["review_vault_root"])
    policy = validate_policy(load_json(_path(registered["policy_path"])))
    _check(vault in policy["review_vault_roots"] and root.is_dir(), "Unregistered review Vault or evidence root.")
    history, batch, kind, opinions, answers = _history(request, job, root, allow_test)
    scope_path, receipt_path, locator_path, matrix_path, clauses_path = (
        _path(request[k + "_path"]) for k in ("scope_manifest", "receipt", "locator_report", "requirements", "clauses")
    )
    acceptance_refs = batch["batch_acceptance"]["evidence"]
    _pinned(scope_path, acceptance_refs, root)
    _pinned(receipt_path, acceptance_refs, root)
    _pinned(locator_path, batch["machine_check"]["evidence"], root)
    packet, receipt = load_json(scope_path), load_json(receipt_path)
    draft_id, scope, hashes = packet["package_id"], packet["scope"], packet["files_sha256"]
    version = sha256_bytes(canonical_json(hashes).removesuffix(b"\n"))
    received = _single(receipt["packages"], "package_id", draft_id)
    _check(receipt["record_type"] == "project_draft_delivery_receipt"
           and received["receipt_decision"] in {"draft_delivery_received", "draft_delivery_received_with_reservations"}
           and version == packet["package_version_sha256"] == received["package_version_sha256"]
           and packet["source_sha256"] == registered["source_sha256"]
           and received["standard"] == packet["standard"] == registered["standard_id"]
           and received["edition"] == packet["edition"] == registered["edition"] and received["scope"] == scope
           and received["verified_provenance_files"] == len(hashes) == packet["file_count"],
           "The received version, edition, scope or count differs from the registered delivery.")
    locator = _single(load_json(locator_path)["packages"], "draft_id", draft_id)
    _check(locator["draft_version"] == version and locator["source_sha256"] == registered["source_sha256"],
           "The quotation ledger belongs to another version.")
    for path in (scope_path, matrix_path, clauses_path):
        _pinned(path, locator["inputs"], root)
    _pinned(matrix_path, packet["source_evidence"], root)
    historical_sources = {_bound(root, ref) for ref in packet["source_evidence"]}
    outputs = _scope_bytes(vault, scope, hashes)
    items = validate_received_items(source_sha256=registered["source_sha256"], standard_id=registered["standard_id"],
        edition=registered["edition"], physical_pages=registered["physical_pages"], scope_files=hashes,
        matrix=load_json(matrix_path), clauses=load_json(clauses_path), locator_package=locator)
    _check(len(items) == received["draft_requirement_count"] == packet["requirements"]
           == batch["counts"]["requirements"] == locator["draft_requirements"], "Requirement scope is incomplete.")

    inputs = {"job_manifest": job["manifest_path"], "history": history, "scope_manifest": scope_path,
              "receipt": receipt_path, "locator": locator_path, "matrix": matrix_path, "clauses": clauses_path}
    # Preserve the original disposition, authorization and engineering replies. They are exhibits, not new decisions.
    exhibits = opinions | historical_sources | {_bound(root, ref) for ref in acceptance_refs}
    exhibit_index = []
    for number, path in enumerate(sorted(exhibits, key=str), 1):
        data = path.read_bytes()
        name = f"evidence/{number:02d}-{path.name}"
        _check(_relative(name).as_posix() == name, "Unsafe evidence filename.")
        outputs["staging/" + name] = data
        inputs[f"exhibit_{number}"] = path
        exhibit_index.append({"path": name, "sha256": sha256_bytes(data)})
    exhibits_by_hash = {entry["sha256"]: entry for entry in exhibit_index}
    follow_ups = [{"fact_id": row["fact_id"], "evidence": [exhibits_by_hash[ref["sha256"]]
                   for ref in row["follow_up_evidence"]]} for row in answers]
    opinion_context = sha256_bytes(canonical_json([packet.get("existing_project_decisions", []), follow_ups]))
    for item in items:
        item["content_sha256"] = sha256_bytes(canonical_json([item["content_sha256"], opinion_context]))
    identity = {key: registered[key] for key in ("job_id", "input_identity", "standard_id", "edition", "source_sha256")}
    package_version = "v-" + sha256_bytes(canonical_json([version, hash_file(history), hash_file(matrix_path),
                                  hash_file(clauses_path), hash_file(locator_path), items, exhibit_index, epoch]))[:32]
    unresolved = [item["item_id"] for item in items
                  if any(item["content"]["requirements"][0][key] == "unknown"
                         for key in ("risk_tier", "requirement_level", "applicability"))]
    package = {"stable_id": draft_id, "package_version": package_version, "topic": "received_delivery",
               "quality_epoch": epoch, "items": items, "exceptions": [], "unresolved_requirements": unresolved,
               "semantic_status": "not_executed", "reference_status": "not_executed", "professional_approval": False}
    report = dict(identity, schema_version="1.0", origin="received_frozen_delivery", input_kind=kind,
                  execution_kind="controlled_test" if kind == "synthetic" else "actual_local", test_only=kind == "synthetic",
                  quality_epoch=epoch, draft_version_sha256=version, source_scope=scope, review_status="pending",
                  professional_approval=False, packages=[package], exceptions=[], attachments=[],
                  original_file_count=len(hashes), verified_span_count=locator["frozen_spans_verified"],
                  project_decisions=packet.get("existing_project_decisions", []), project_follow_ups=follow_ups,
                  historical_exceptions=packet.get("exceptions", []), evidence=exhibit_index)
    outputs["staging/evidence/received-scope.json"] = canonical_json(report)
    title = f"{registered['standard_id']} {registered['edition']}　已冻结交付复审"
    index = ["# " + title, "", f"交付编号 {draft_id}。本包保留原交付的 {len(items)} 条要求和 {len(hashes)} 个文件。",
             "复审状态为待审。原有审核意见及其记录随包提供。", "", "## 要求与原文引文", ""]
    for item in items:
        index.append(f"- [{item['item_id']}]({quote(item['note'])}) · {item['clause_id']} · {len(item['spans'])} 处引文")
    if report["project_decisions"] or follow_ups:
        index.extend(["", "## 已登记的项目意见", ""])
        for decision in report["project_decisions"]:
            index.append(f"- {decision['clause']}　{decision['current_project_note']}")
        for answer in follow_ups:
            links = [f"[{Path(e['path']).name}]({quote(e['path'])})" for e in answer["evidence"]]
            index.append(f"- {answer['fact_id']}　" + " · ".join(links))
    index.extend(["", "## 审核依据", "", "- [版本、引文位置与证据清单](evidence/received-scope.json)"])
    for entry in exhibit_index:
        index.append(f"- [{Path(entry['path']).name}]({quote(entry['path'])})")
    outputs["staging/index.md"] = ("\n".join(index) + "\n").encode("utf-8")
    outputs["bundle-request.json"] = canonical_json(request)
    outputs["bundle-manifest.json"] = canonical_json(report)
    refs = [{"role": role, "path": str(p), "sha256": hash_file(p)} for role, p in sorted(inputs.items())]
    return report, outputs, refs


def render_received_bundle(request: dict[str, Any]) -> tuple[bool, list[str]]:
    job = validate_workflow_job(_path(request["manifest_path"]))
    stage_dir = resolve_workflow_stage_directory(job, request["stage_id"])
    epoch = assert_quality_consumable(job["manifest_path"], stage_kind="staging")
    _, outputs, inputs = _derive(request, job, allow_test=request["allow_controlled_test"], epoch=epoch)
    record = build_workflow_stage_record(job=job, stage_id=request["stage_id"], stage_type="received_audit_bundle",
        request=request, inputs=inputs, outputs=[{"path": k, "sha256": sha256_bytes(v)} for k, v in sorted(outputs.items())])
    created = commit_workflow_stage(stage_dir=stage_dir, record=record, output_bytes=outputs)
    return created, sorted([*outputs, "stage-manifest.json"])


def _read_received_stage(stage_path: Path, *, allow_controlled_test: bool, historical: bool) -> dict[str, Any]:
    stage = validate_workflow_stage(stage_path, expected_stage_type="received_audit_bundle", allow_controlled_test=allow_controlled_test)
    paths, record = stage["output_paths"], stage["manifest"]
    request = load_workflow_request(paths["bundle-request.json"], "received_bundle_request")
    _check(_path(request["manifest_path"]) == stage["job"]["manifest_path"] and request["stage_id"] == record["stage_id"]
           and sha256_bytes(canonical_json(request)) == record["request_sha256"], "Committed request differs.")
    # Ledger history describes the original decision under the epoch committed with its bundle.
    epoch = (load_json(paths["bundle-manifest.json"])["quality_epoch"] if historical
             else assert_quality_consumable(stage["job"]["manifest_path"], stage_kind="staging"))
    report, outputs, inputs = _derive(request, stage["job"], allow_test=allow_controlled_test, epoch=epoch)
    _check(record["inputs"] == inputs and paths.keys() == outputs.keys()
           and all(paths[k].read_bytes() == v for k, v in outputs.items()), "Received bundle recomputation differs.")
    return {"stage": stage, "files": paths, "bundle": report, "packages": report["packages"],
            "quality_epoch": report["quality_epoch"], "exceptions": report["exceptions"],
            "input_kind": report["input_kind"], "test_only": report["test_only"], "execution_kind": report["execution_kind"],
            "provenance": {"origin": report["origin"], "draft_version_sha256": report["draft_version_sha256"]}}


def load_received_bundle(stage_path: Path, *, allow_controlled_test: bool = False) -> dict[str, Any]:
    return _read_received_stage(stage_path, allow_controlled_test=allow_controlled_test, historical=False)


def load_received_history_manifest(stage_path: Path, *, allow_controlled_test: bool) -> dict[str, Any]:
    """Rebuild the original manifest for an existing ledger event at its recorded epoch."""
    return _read_received_stage(stage_path, allow_controlled_test=allow_controlled_test, historical=True)["bundle"]
