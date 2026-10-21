"""Record user-declared activity against a validated isolated job."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
from collections import Counter
from typing import Any

from job_contract import ContractError, canonical_json, is_link_or_reparse, is_within, load_json, load_json_bytes, resolve_local_path, validate_job_manifest
from json_io import configure_utf8_output


EXIT_CODES = {"recorded": 0, "duplicate": 0, "reported": 0, "insufficient_evidence": 2, "rejected": 3, "conflict": 4}
EVENT_FIELDS = {
    "schema_version", "event_id", "job_id", "standard_id", "edition", "software_version", "stage",
    "run_id", "cold_run", "scope_id", "delivery_endpoint", "actor_id", "category", "start", "end",
    "operation_count", "evidence_kind",
}
CATEGORIES = {"review", "decision", "entry", "rework", "machine_wait", "cache_rerun", "preparation"}


def _response(status: str, code: str, **fields: Any) -> int:
    print(json.dumps({"status": status, "code": code, **fields}, ensure_ascii=False, sort_keys=True))
    return EXIT_CODES[status]


def _validate_event(event: dict[str, Any], manifest: dict[str, Any]) -> None:
    if set(event) != EVENT_FIELDS or event.get("schema_version") != "1.0":
        raise ContractError("invalid_event", "Event fields do not match activity schema 1.0.")
    for key in EVENT_FIELDS - {"cold_run", "operation_count", "schema_version", "start", "end"}:
        if not isinstance(event.get(key), str) or not event[key].strip():
            raise ContractError("invalid_event", f"{key} must be a non-empty string.")
    if event["category"] not in CATEGORIES or event["evidence_kind"] not in {"actual", "test_only"}:
        raise ContractError("invalid_event", "category or evidence_kind is unsupported.")
    if not isinstance(event["cold_run"], bool):
        raise ContractError("invalid_event", "cold_run must be a JSON boolean.")
    count = event["operation_count"]
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise ContractError("invalid_event", "operation_count must be a non-negative integer.")
    if event["category"] == "machine_wait" and count != 0:
        raise ContractError("invalid_event", "machine_wait operation_count must be zero.")
    if not isinstance(event["start"], str) or not isinstance(event["end"], str):
        raise ContractError("invalid_event_time", "start and end must be ISO timestamp strings with timezone.")
    try:
        start = datetime.fromisoformat(event["start"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(event["end"].replace("Z", "+00:00"))
        if start.utcoffset() is None or end.utcoffset() is None or end < start:
            raise ValueError
    except ValueError as error:
        raise ContractError("invalid_event_time", "start and end must be ordered ISO timestamps with timezone.") from error
    for key in ("job_id", "standard_id", "edition"):
        if event[key] != manifest.get(key):
            raise ContractError("event_identity_mismatch", f"Event {key} does not match its registered job.")


def _locked_append(path: Path, event: dict[str, Any], manifest: dict[str, Any]) -> tuple[str, int]:
    """Append one event while serializing duplicate checks across local processes."""
    lock_path = path.with_name("activities.lock")
    try:
        safe_log_path = resolve_local_path(str(path))
        safe_lock_path = resolve_local_path(str(lock_path))
    except ContractError as error:
        raise ContractError("unsafe_activity_log", "Activity log and lock cannot contain links or reparse points.") from error
    if safe_log_path != path or safe_lock_path != lock_path:
        raise ContractError("unsafe_activity_log", "Activity log and lock cannot be links or reparse points.")
    with lock_path.open("a+b") as lock_file:
        if sys.platform == "win32":
            import msvcrt

            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            existing: list[dict[str, Any]] = []
            if path.exists():
                raw = path.read_bytes()
                if raw and not raw.endswith(b"\n"):
                    raise ContractError("corrupt_activity_log", "Activity log ends with an incomplete record.")
                for line in raw.splitlines():
                    try:
                        prior = load_json_bytes(line)
                        _validate_event(prior, manifest)
                        existing.append(prior)
                    except ContractError as error:
                        raise ContractError("corrupt_activity_log", "Activity log contains an invalid record.") from error
            seen_ids: set[str] = set()
            for prior in existing:
                prior_id = prior.get("event_id")
                if not isinstance(prior_id, str) or prior_id in seen_ids:
                    raise ContractError("corrupt_activity_log", "Activity log repeats or omits an event_id.")
                seen_ids.add(prior_id)
                if prior.get("event_id") == event["event_id"]:
                    if canonical_json(prior) == canonical_json(event):
                        return "duplicate", len(existing)
                    raise ContractError("event_id_conflict", "event_id already exists with different contents.")
            for prior in existing:
                if prior.get("run_id") == event["run_id"]:
                    for field in ("job_id", "standard_id", "edition", "software_version", "actor_id", "scope_id", "delivery_endpoint", "cold_run", "evidence_kind"):
                        if prior.get(field) != event[field]:
                            raise ContractError("run_binding_conflict", f"Activity run has inconsistent {field} values.")
            with path.open("ab") as activity_file:
                activity_file.write(canonical_json(event))
            return "recorded", len(existing) + 1
        finally:
            if sys.platform == "win32":
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _record(manifest_path: Path, event_path: Path) -> int:
    validated = validate_job_manifest(manifest_path)
    manifest = validated["manifest"]
    event = load_json(event_path)
    _validate_event(event, manifest)
    activity_path = Path(manifest["job_dir"]) / "activities.jsonl"
    status, count = _locked_append(activity_path, event, manifest)
    return _response(status, status, job_id=manifest["job_id"], event_id=event["event_id"], records=count)


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _union_microseconds(intervals: list[tuple[datetime, datetime]]) -> int:
    if not intervals:
        return 0
    ordered = sorted(intervals)
    start, end = ordered[0]
    total = 0
    for next_start, next_end in ordered[1:]:
        if next_start <= end:
            end = max(end, next_end)
        else:
            total += (end - start) // timedelta(microseconds=1)
            start, end = next_start, next_end
    return total + (end - start) // timedelta(microseconds=1)


def _descriptor(item: Any) -> tuple[dict[str, Any], dict[str, Any], tuple[str, ...], list[dict[str, Any]]]:
    required = {
        "manifest_path", "run_id", "software_version", "scope_id", "delivery_endpoint", "cold_run",
        "evidence_kind", "completed", "completion_evidence_ref",
    }
    if not isinstance(item, dict) or set(item) != required or not isinstance(item.get("manifest_path"), str):
        raise ContractError("invalid_run_descriptor", "Each run descriptor must contain the declared completion and comparison fields.")
    for key in ("run_id", "software_version", "scope_id", "delivery_endpoint"):
        if not isinstance(item[key], str) or not item[key].strip():
            raise ContractError("invalid_run_descriptor", f"{key} must be a non-empty string.")
    if not isinstance(item["completion_evidence_ref"], str):
        raise ContractError("invalid_run_descriptor", "completion_evidence_ref must be a string.")
    if not isinstance(item["cold_run"], bool) or not isinstance(item["completed"], bool) or item["evidence_kind"] not in {"actual", "test_only"}:
        raise ContractError("invalid_run_descriptor", "cold_run/completed/evidence_kind is invalid.")
    registration = validate_job_manifest(Path(item["manifest_path"]))
    manifest = registration["manifest"]
    comparison_key = (
        manifest["standard_id"], manifest["edition"], manifest["source_sha256"],
        item["scope_id"], item["delivery_endpoint"],
    )
    log_path = Path(manifest["job_dir"]) / "activities.jsonl"
    if not log_path.is_file():
        return item, manifest, comparison_key, []
    if is_link_or_reparse(log_path):
        raise ContractError("unsafe_activity_log", "Activity log cannot be a link or reparse point.")
    raw = log_path.read_bytes()
    if raw and not raw.endswith(b"\n"):
        raise ContractError("corrupt_activity_log", "Activity log ends with an incomplete record.")
    records: list[dict[str, Any]] = []
    for line in raw.splitlines():
        try:
            event = load_json_bytes(line)
            _validate_event(event, manifest)
            records.append(event)
        except ContractError as error:
            raise ContractError("corrupt_activity_log", "Activity log contains an invalid record.") from error
    if len({event["event_id"] for event in records}) != len(records):
        raise ContractError("corrupt_activity_log", "Activity log repeats an event_id.")
    events = [event for event in records if event.get("run_id") == item["run_id"]]
    if len(events) != len({event.get("event_id") for event in events}):
        raise ContractError("duplicate_event_id", "Activity log repeats an event_id.")
    for event in events:
        _validate_event(event, manifest)
        for field in ("software_version", "scope_id", "delivery_endpoint", "cold_run", "evidence_kind"):
            if event[field] != item[field]:
                raise ContractError("run_binding_mismatch", f"Activity record {field} disagrees with its run descriptor.")
    actors = {event["actor_id"] for event in events}
    if len(actors) > 1:
        raise ContractError("run_binding_mismatch", "Activity records in a run disagree on actor_id.")
    return item, manifest, comparison_key, events


def _run_totals(items: list[tuple[dict[str, Any], dict[str, Any], tuple[str, ...], list[dict[str, Any]]]]) -> dict[str, Any]:
    core = {"review", "decision", "entry", "rework"}
    intervals: dict[str, list[tuple[datetime, datetime]]] = {}
    operations = 0
    costs: dict[str, dict[str, float | int]] = {
        category: {"hours": 0.0, "operations": 0} for category in ("machine_wait", "cache_rerun", "preparation")
    }
    per_standard: dict[str, dict[str, Any]] = {}
    per_standard_intervals: dict[str, dict[str, list[tuple[datetime, datetime]]]] = {}
    for descriptor, manifest, _, events in items:
        standard_key = (
            f"{manifest['standard_id']}@{manifest['edition']} source={manifest['source_sha256']} "
            f"scope={descriptor['scope_id']} endpoint={descriptor['delivery_endpoint']}"
        )
        standard = per_standard.setdefault(standard_key, {"human_seconds": 0.0, "operations": 0, "runs": []})
        standard["runs"].append(descriptor["run_id"])
        for event in events:
            start, end = _instant(event["start"]), _instant(event["end"])
            category = event["category"]
            if category in core and event["evidence_kind"] in {"actual", "test_only"} and event["cold_run"]:
                intervals.setdefault(event["actor_id"], []).append((start, end))
                per_standard_intervals.setdefault(standard_key, {}).setdefault(event["actor_id"], []).append((start, end))
                operations += event["operation_count"]
                standard["operations"] += event["operation_count"]
            elif category in costs:
                costs[category]["hours"] = float(costs[category]["hours"]) + (end - start).total_seconds() / 3600
                costs[category]["operations"] = int(costs[category]["operations"]) + event["operation_count"]
                if category in core:
                    continue
    for standard_key, by_actor in per_standard_intervals.items():
        micros = sum(_union_microseconds(value) for value in by_actor.values())
        per_standard[standard_key]["human_seconds"] = micros / 1_000_000
    human_microseconds = sum(_union_microseconds(value) for value in intervals.values())
    seconds = human_microseconds / 1_000_000
    return {
        "human_seconds": seconds, "human_hours": human_microseconds / 3_600_000_000,
        "operations": operations, "costs": costs, "per_standard": per_standard,
        "_human_microseconds": human_microseconds,
    }


def _unambiguous_runs(
    items: list[tuple[dict[str, Any], dict[str, Any], tuple[str, ...], list[dict[str, Any]]]],
    *,
    excluded_run_ids: set[str] | None = None,
) -> list[tuple[dict[str, Any], dict[str, Any], tuple[str, ...], list[dict[str, Any]]]]:
    run_counts = Counter(row[0]["run_id"] for row in items)
    key_counts = Counter(row[2] for row in items)
    excluded = excluded_run_ids or set()
    return [
        row for row in items
        if run_counts[row[0]["run_id"]] == 1 and key_counts[row[2]] == 1 and row[0]["run_id"] not in excluded
    ]


def _metric(
    baseline: float | int,
    candidate: float | int,
    *,
    exact_baseline: int | None = None,
    exact_candidate: int | None = None,
) -> dict[str, Any]:
    denominator = baseline if exact_baseline is None else exact_baseline
    numerator_candidate = candidate if exact_candidate is None else exact_candidate
    if denominator == 0:
        return {"baseline_total": baseline, "candidate_total": candidate, "reduction": None, "threshold": 0.70, "threshold_met": None, "status": "insufficient_evidence"}
    reduction = (denominator - numerator_candidate) / denominator
    threshold_met = numerator_candidate * 10 <= denominator * 3
    return {"baseline_total": baseline, "candidate_total": candidate, "reduction": reduction, "threshold": 0.70, "threshold_met": threshold_met, "status": "calculated"}


def _category_overlaps(
    items: list[tuple[dict[str, Any], dict[str, Any], tuple[str, ...], list[dict[str, Any]]]],
) -> list[dict[str, Any]]:
    by_actor: dict[str, list[dict[str, Any]]] = {}
    for descriptor, manifest, _, events in items:
        for event in events:
            by_actor.setdefault(event["actor_id"], []).append({
                "start": _instant(event["start"]), "end": _instant(event["end"]),
                "category": event["category"], "event_id": event["event_id"],
                "job_id": manifest["job_id"], "run_id": descriptor["run_id"],
                "standard_id": manifest["standard_id"], "edition": manifest["edition"],
            })
    overlaps: list[dict[str, Any]] = []
    for actor_id, events in by_actor.items():
        for index, left in enumerate(events):
            for right in events[index + 1 :]:
                start = max(left["start"], right["start"])
                end = min(left["end"], right["end"])
                if left["category"] == right["category"] or end <= start:
                    continue
                overlaps.append({
                    "actor_id": actor_id,
                    "categories": sorted([left["category"], right["category"]]),
                    "overlap_seconds": (end - start).total_seconds(),
                    "event_ids": sorted([left["event_id"], right["event_id"]]),
                    "run_ids": sorted([left["run_id"], right["run_id"]]),
                    "job_ids": sorted([left["job_id"], right["job_id"]]),
                    "standards": sorted({f"{left['standard_id']}@{left['edition']}", f"{right['standard_id']}@{right['edition']}"}),
                })
    return sorted(overlaps, key=lambda item: (item["actor_id"], item["event_ids"], item["categories"]))


def _report(request_path: Path) -> int:
    request = load_json(request_path)
    if set(request) != {"schema_version", "baseline_runs", "candidate_runs", "output_path"} or request["schema_version"] != "1.0" or not isinstance(request["output_path"], str):
        raise ContractError("invalid_report_request", "Report request fields do not match schema 1.0.")
    if not isinstance(request["baseline_runs"], list) or not request["baseline_runs"] or not isinstance(request["candidate_runs"], list) or not request["candidate_runs"]:
        raise ContractError("invalid_report_request", "baseline_runs and candidate_runs must be non-empty arrays.")
    baseline = [_descriptor(row) for row in request["baseline_runs"]]
    candidate = [_descriptor(row) for row in request["candidate_runs"]]
    issues: list[str] = []
    for label, side in (("baseline", baseline), ("candidate", candidate)):
        keys = [row[2] for row in side]
        if len(keys) != len(set(keys)):
            issues.append(f"{label} contains duplicate comparison keys.")
        ids = [row[0]["run_id"] for row in side]
        if len(ids) != len(set(ids)):
            issues.append(f"{label} repeats a run_id.")
    base_ids = {row[0]["run_id"] for row in baseline}
    candidate_ids = {row[0]["run_id"] for row in candidate}
    if base_ids & candidate_ids:
        issues.append("A run_id appears on both comparison sides.")
    if {row[2] for row in baseline} != {row[2] for row in candidate}:
        issues.append("Baseline and candidate comparison key sets differ.")
    for row in baseline + candidate:
        descriptor, _, _, events = row
        if not descriptor["completed"] or not descriptor["completion_evidence_ref"].strip():
            issues.append(f"Run {descriptor['run_id']} lacks a completion declaration or evidence reference.")
        if not events:
            issues.append(f"Run {descriptor['run_id']} has no activity evidence.")
    simulated = any(row[0]["evidence_kind"] == "test_only" for row in baseline + candidate)
    if any(row[0]["cold_run"] is not True for row in baseline + candidate):
        issues.append("Primary comparison requires cold runs on both sides.")
    if any(row[0]["evidence_kind"] != "actual" for row in baseline + candidate):
        issues.append("Primary comparison requires actual evidence on both sides.")
    shared_run_ids = base_ids & candidate_ids
    report_baseline = _unambiguous_runs(baseline, excluded_run_ids=shared_run_ids)
    report_candidate = _unambiguous_runs(candidate, excluded_run_ids=shared_run_ids)
    baseline_totals, candidate_totals = _run_totals(report_baseline), _run_totals(report_candidate)
    base_hours, candidate_hours = baseline_totals["human_hours"], candidate_totals["human_hours"]
    metrics = {
        "human_hours": _metric(
            base_hours, candidate_hours,
            exact_baseline=int(baseline_totals["_human_microseconds"]),
            exact_candidate=int(candidate_totals["_human_microseconds"]),
        ),
        "operations": _metric(baseline_totals["operations"], candidate_totals["operations"]),
    }
    global_insufficient = bool(issues or simulated)
    if metrics["human_hours"]["status"] == "insufficient_evidence":
        issues.append("Human-hours baseline is zero.")
    if metrics["operations"]["status"] == "insufficient_evidence":
        issues.append("Operation-count baseline is zero.")
    if global_insufficient:
        for metric in metrics.values():
            metric["reduction"] = None
            metric["threshold_met"] = None
            metric["status"] = "insufficient_evidence"
    insufficient = global_insufficient or any(metric["status"] == "insufficient_evidence" for metric in metrics.values())
    status = "insufficient_evidence" if insufficient else "reported"
    report: dict[str, Any] = {
        "schema_version": "1.0", "status": status,
        "evidence_kind": "test_only" if simulated else "actual", "metrics": metrics,
        "baseline": {key: value for key, value in baseline_totals.items() if key != "_human_microseconds"},
        "candidate": {key: value for key, value in candidate_totals.items() if key != "_human_microseconds"},
        "per_standard": {"baseline": baseline_totals["per_standard"], "candidate": candidate_totals["per_standard"]},
        "overlap_disclosure": "Core intervals are unioned by actor across runs and standards; category details are not additive.",
        "category_overlaps": {"baseline": _category_overlaps(report_baseline), "candidate": _category_overlaps(report_candidate)},
        "excluded_costs": {"baseline": baseline_totals["costs"], "candidate": candidate_totals["costs"]},
        "evidence_issues": issues,
        "limitations": ["Completion evidence references are user declarations; this report does not prove work occurred.", "Threshold calculations do not constitute engineering approval or qualification."],
    }
    target = resolve_local_path(str(request["output_path"]))
    allowed_dirs = {Path(row[1]["job_dir"]) for row in baseline + candidate}
    if not any(is_within(target, directory) and target != directory for directory in allowed_dirs):
        raise ContractError("unsafe_report_target", "Report output must be inside a registered job directory.")
    if target.name in {"manifest.json", "capabilities.json", "preflight-report.json", "activities.jsonl", "activities.lock"}:
        raise ContractError("unsafe_report_target", "Report cannot replace a registration or activity artifact.")
    content = canonical_json(report)
    target.parent.mkdir(parents=False, exist_ok=True)
    if target.exists():
        if target.read_bytes() != content:
            raise ContractError("report_target_conflict", "A different report already exists at output_path.")
        return _response("insufficient_evidence" if status == "insufficient_evidence" else "reported", status, output_path=str(target), report_sha256=hashlib.sha256(content).hexdigest())
    try:
        with target.open("xb") as stream:
            stream.write(content)
    except FileExistsError:
        if target.read_bytes() != content:
            raise ContractError("report_target_conflict", "A different report already exists at output_path.")
    return _response("insufficient_evidence" if status == "insufficient_evidence" else "reported", status, output_path=str(target), report_sha256=hashlib.sha256(content).hexdigest())


def main(argv: list[str] | None = None) -> int:
    configure_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record")
    record.add_argument("--manifest", required=True, type=Path)
    record.add_argument("--event", required=True, type=Path)
    report = commands.add_parser("report")
    report.add_argument("--request", required=True, type=Path)
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "record":
            return _record(arguments.manifest, arguments.event)
        return _report(arguments.request)
    except ContractError as error:
        status = "conflict" if error.code in {"event_id_conflict", "corrupt_activity_log", "report_target_conflict"} else "rejected"
        return _response(status, error.code, next_steps=[str(error)])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return _response("rejected", "invalid_activity", next_steps=[str(error)])


if __name__ == "__main__":
    raise SystemExit(main())
