"""Content-addressed cache records for typed workflow machine stages."""

from __future__ import annotations

import hashlib
import argparse
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time
from typing import Any

from job_contract import canonical_json, hash_file, is_link_or_reparse, is_within, load_json


class CacheError(Exception):
    """A cache record is unsafe or internally inconsistent."""


def signature(*, command_kind: str, request: dict[str, Any], manifest_path: Path) -> tuple[str, dict[str, Any]] | None:
    """Build a complete signature for a supported deterministic source stage."""
    if command_kind not in {"source_text", "source_ocr", "articles_build"}:
        return None
    from job_contract import validate_job_manifest
    from source_contract import artifact_inputs

    registration = validate_job_manifest(manifest_path)
    manifest = registration["manifest"]
    scripts = Path(__file__).resolve().parent
    repository = scripts.parent
    component_names = {"source_contract.py", "job_contract.py", "json_io.py", "workflow.py", "workflow_cache.py"}
    schema_names = {
        "source_stage_manifest.schema.json", "job_policy.schema.json", "job_manifest.schema.json",
        "job_capabilities.schema.json", "job_preflight_report.schema.json", "workflow_cache_entry.schema.json",
    }
    if command_kind == "source_text":
        component_names.add("source_text.py")
        schema_names.add("source_text_request.schema.json")
    elif command_kind == "source_ocr":
        component_names.update({"source_ocr.py", "local_ocr_worker.py"})
        schema_names.update({"source_ocr_request.schema.json", "source_ocr_raw.schema.json",
            "source_ocr_backend_run.schema.json", "source_ocr_backend_config.schema.json"})
    else:
        component_names.update({"draft_articles.py", "workflow_contract.py", "workflow_task.py",
            "validate_translation.py", "quality_control.py"})
        schema_names.update({"draft_articles_request.schema.json", "draft_articles_report.schema.json",
            "workflow_stage_manifest.schema.json", "workflow_stage_registry.json", "source_candidates.schema.json",
            "source_advance_request.schema.json", "source_advance_validate_request.schema.json",
            "workflow_export_request.schema.json", "workflow_task.schema.json", "workflow_trace.schema.json",
            "workflow_result.schema.json", "workflow_import_request.schema.json",
            "workflow_imported_result.schema.json", "workflow_import_report.schema.json",
            "workflow_translation_draft.schema.json"})
    code_hashes: dict[str, str] = {}
    for name in sorted(component_names):
        path = scripts / name
        if is_link_or_reparse(path) or not path.is_file():
            return None
        code_hashes[path.name] = hash_file(path)
    schema_hashes: dict[str, str] = {}
    for name in sorted(schema_names):
        path = repository / "schemas" / name
        if not path.is_file() or is_link_or_reparse(path):
            return None
        schema_hashes[path.name] = hash_file(path)
    input_hashes = artifact_inputs(manifest_path, registration)
    from quality_control import resolve_quality_control
    quality = resolve_quality_control(manifest_path, stage_kind="source", purpose="integrity_only")
    request_params = {key: value for key, value in request.items() if key not in {"stage_id", "manifest_path"}}
    parser_material: dict[str, str] = {}
    try:
        parser_material["pypdf"] = importlib.metadata.version("pypdf")
    except importlib.metadata.PackageNotFoundError:
        return None
    runtime_material: dict[str, Any] = {
        "implementation": platform.python_implementation(), "version": platform.python_version(),
    }
    execution = {"kind": "actual_local", "controlled_test": False}
    if command_kind == "source_text":
        parser_material = {"pypdf": parser_material["pypdf"]}
    elif command_kind == "source_ocr":
        from source_ocr import _validate_config
        from job_contract import resolve_local_path

        config_path = resolve_local_path(str(request["backend_config_path"]), require_exists=True)
        config, config_inputs = _validate_config(config_path, str(request.get("input_kind", "")))
        backend_kind = config["backend_kind"]
        if backend_kind not in {"rapidocr_onnxruntime", "controlled_test"}:
            return None
        execution = {"kind": "controlled_test" if backend_kind == "controlled_test" else "actual_local",
                     "controlled_test": backend_kind == "controlled_test"}
        if backend_kind == "controlled_test" and request.get("input_kind") != "synthetic":
            return None
        executable_hashes: dict[str, str] = {}
        executable_paths = {"python_executable": Path(config["python_executable"]),
                            "renderer_executable": Path(config["renderer_executable"])}
        for index, value in enumerate(config.get("worker_command", [])):
            if index == 0:
                executable_paths["worker_executable"] = Path(value)
        for role, path in executable_paths.items():
            if is_link_or_reparse(path) or not path.is_file():
                return None
            executable_hashes[role] = hash_file(path)
        config_input_hashes = [{"role": item["role"], "sha256": item["sha256"]} for item in config_inputs]
        if backend_kind == "rapidocr_onnxruntime":
            version_query = (
                "import importlib.metadata as m, json; "
                "print(json.dumps({n:m.version(n) for n in ('rapidocr-onnxruntime','onnxruntime')}))"
            )
            try:
                result = subprocess.run([config["python_executable"], "-X", "utf8", "-c", version_query],
                    capture_output=True, text=True, encoding="utf-8", timeout=15, check=False)
                versions = json.loads(result.stdout) if result.returncode == 0 else None
            except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
                versions = None
            if (not isinstance(versions, dict) or set(versions) != {"rapidocr-onnxruntime", "onnxruntime"}
                    or any(not isinstance(value, str) or not value for value in versions.values())
                    or versions["rapidocr-onnxruntime"] != "1.4.4"):
                return None
            parser_material.update({"rapidocr-onnxruntime": versions["rapidocr-onnxruntime"],
                               "onnxruntime": versions["onnxruntime"]}
            )
        else:
            # Controlled workers are identified by their executable/argument bytes and stay test-only.
            parser_material["controlled_worker_sha256"] = executable_hashes.get("worker_executable", "")
        request_params["backend_config"] = config
        request_params["backend_config_inputs"] = config_input_hashes
        request_params["executable_sha256"] = executable_hashes
        runtime_material["configured_python_sha256"] = executable_hashes["python_executable"]
    else:
        from draft_articles import ZH_LANGS, _current_scope
        from workflow_task import load_translation_stage
        from job_contract import resolve_local_path

        candidate_path = resolve_local_path(str(request["candidate_stage_manifest_path"]), require_exists=True)
        advance_path = resolve_local_path(str(request["source_advance_manifest_path"]), require_exists=True)
        job, candidate_stage, advance_stage, blocks = _current_scope(
            manifest_path, candidate_path, advance_path, bool(request.get("allow_controlled_test", False)))
        block_ids = [item["block_id"] for item in blocks]
        if set(request.get("expected_block_ids", [])) != set(block_ids):
            return None
        lang = str(blocks[0].get("source_lang", "und")).lower() if blocks else "und"
        translation_required = not (lang in ZH_LANGS or lang.startswith("zh-"))
        translation_paths = [resolve_local_path(str(item), require_exists=True)
                             for item in request.get("translation_stage_manifest_paths", [])]
        if not translation_required and translation_paths:
            return None
        translations: list[dict[str, Any]] = []
        for path in translation_paths:
            loaded = load_translation_stage(path, allow_controlled_test=bool(request.get("allow_controlled_test", False)))
            translation = loaded["translation"]
            producer = translation.get("producer")
            if (not isinstance(producer, dict) or not producer.get("model") or not producer.get("effort")
                    or not translation.get("task_id") or not translation.get("attempt_id")
                    or not translation.get("task_ref") or translation.get("evidence_kind") not in {"actual", "test_only"}):
                return None
            translations.append({"task_id": translation["task_id"], "attempt_id": translation["attempt_id"],
                "task_ref": translation["task_ref"], "producer": producer,
                "execution_kind": translation.get("execution_kind"), "evidence_kind": translation.get("evidence_kind"),
                "test_only": translation.get("test_only"), "input_kind": translation.get("input_kind"),
                "source_execution_kind": translation.get("source_execution_kind")})
        if translation_required and len(translations) != len(block_ids):
            return None
        if len(translations) != len(set(item["task_id"] for item in translations)):
            return None

        # Walk typed ancestor manifests so a changed raw model trace/result invalidates
        # the article cache even if a stage-manifest path itself remains unchanged.
        dependency_files: dict[str, str] = {}
        pending = [manifest_path, candidate_path, advance_path, *translation_paths]
        while pending:
            current = resolve_local_path(str(pending.pop()), require_exists=True)
            if is_link_or_reparse(current) or not current.is_file():
                return None
            current = current.resolve(strict=True)
            current_text = str(current)
            if current_text in dependency_files:
                continue
            dependency_files[current_text] = hash_file(current)
            if current.name != "stage-manifest.json":
                continue
            stage_record = load_json(current)
            stage_root = current.parent
            for item in stage_record.get("inputs", []):
                if isinstance(item, dict) and isinstance(item.get("path"), str):
                    pending.append(Path(item["path"]))
            for item in stage_record.get("outputs", []):
                if isinstance(item, dict) and isinstance(item.get("path"), str):
                    relative = Path(item["path"])
                    if relative.is_absolute() or ".." in relative.parts:
                        return None
                    pending.append(stage_root / relative)
        candidate_document = load_json(candidate_stage["output_paths"]["candidates.json"])
        source_producer = candidate_document.get("producer", {})
        if (not isinstance(source_producer, dict) or not source_producer.get("component")
                or not source_producer.get("component_version") or source_producer.get("component_version") == "unknown"):
            return None
        execution = {"kind": "machine_draft", "controlled_test":
            source_producer.get("execution_kind") == "controlled_test" or any(item["test_only"] for item in translations),
            "input_kind": candidate_document.get("input_kind"),
            "source_execution_kind": source_producer.get("execution_kind"),
            "source_stage_type": candidate_stage["manifest"].get("stage_type"),
            "translation_required": translation_required, "translations": translations}
        parser_material = {"component": source_producer["component"],
            "component_version": source_producer["component_version"]}
        request_params["dependency_sha256"] = [{"path": path, "sha256": digest}
            for path, digest in sorted(dependency_files.items())]
    material = {
        "schema_version": "1.0",
        "job": {key: manifest.get(key) for key in ("job_id", "input_identity", "standard_id", "edition", "source_sha256")},
        "input_kind": manifest.get("input_kind"),
        "execution": execution,
        "quality_epoch": quality["quality_epoch"],
        "request": request_params,
        "inputs": [{"role": item["role"], "sha256": item["sha256"]} for item in input_hashes],
        "parser": parser_material,
        "runtime": runtime_material,
        "code_sha256": code_hashes,
        "schema_sha256": schema_hashes,
    }
    if command_kind == "source_ocr":
        from job_contract import resolve_local_path
        source_path = resolve_local_path(str(manifest["source_pdf"]), require_exists=True)
        material["native_source_path"] = str(source_path)
    return hashlib.sha256(canonical_json(material)).hexdigest(), material


def _cache_root(job_root: Path, *, create: bool = True) -> Path:
    target = job_root / "workflow-cache"
    if is_link_or_reparse(job_root) or is_link_or_reparse(target):
        raise CacheError("unsafe_cache_path")
    if target.exists() and not target.is_dir():
        raise CacheError("unsafe_cache_path")
    if create:
        target.mkdir(parents=True, exist_ok=True)
    return target


def lookup(job_root: Path, key: str, material: dict[str, Any], *, create_root: bool = True) -> tuple[str, dict[str, Any] | None]:
    """Return miss, invalid, or a structurally verified entry without modifying evidence."""
    root = _cache_root(job_root, create=create_root)
    path = root / f"{key}.json"
    if not path.exists():
        return "miss", None
    if is_link_or_reparse(path) or not path.is_file() or not is_within(path.resolve(), job_root.resolve()):
        return "invalid", None
    try:
        value = load_json(path)
        from workflow import WorkflowFailure, _schema
        try:
            _schema(value, "workflow_cache_entry")
        except WorkflowFailure:
            return "invalid", None
        unsigned = {name: item for name, item in value.items() if name != "manifest_sha256"}
        digest = hashlib.sha256(canonical_json(unsigned)).hexdigest()
        if (value.get("schema_version") != "1.0" or value.get("cache_key") != key
                or value.get("key_material") != material or value.get("manifest_sha256") != digest):
            return "invalid", None
        paths = value.get("output_paths")
        hashes = value.get("output_sha256")
        if not isinstance(paths, dict) or not isinstance(hashes, dict) or set(paths) != set(hashes) or not paths:
            return "invalid", None
        for name, raw_path in paths.items():
            output = Path(raw_path)
            if (not output.is_absolute() or is_link_or_reparse(output) or not output.is_file()
                    or not is_within(output.resolve(), job_root.resolve()) or hash_file(output) != hashes[name]):
                return "invalid", None
        return "hit", value
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return "invalid", None


def store(job_root: Path, entry: dict[str, Any]) -> bool:
    """Commit a new immutable entry, manifest last; preserve any existing evidence."""
    key = str(entry["cache_key"])
    root = _cache_root(job_root)
    path = root / f"{key}.json"
    lock = root / f"{key}.lock"
    if is_link_or_reparse(path) or is_link_or_reparse(lock):
        raise CacheError("unsafe_cache_path")
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(canonical_json({"pid": os.getpid(), "cache_key": key}))
            stream.flush()
            os.fsync(stream.fileno())
        if path.exists():
            return False
        unsigned = dict(entry)
        unsigned.pop("manifest_sha256", None)
        record = {**unsigned, "manifest_sha256": hashlib.sha256(canonical_json(unsigned)).hexdigest()}
        temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
        try:
            with temporary.open("xb") as stream:
                stream.write(canonical_json(record))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
        return True
    finally:
        try:
            lock.unlink()
        except FileNotFoundError:
            pass


def elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def inspect_request(request_path: Path) -> int:
    """Read-only inspection using the strict public workflow request and current typed validators."""
    from workflow import (
        WorkflowFailure, _dag, _job_scope, _registration_path_for, _schema, _verify_completed,
    )
    from workflow_contract import WorkflowError, load_workflow_request
    from job_contract import ContractError, resolve_local_path, validate_job_manifest

    try:
        request = load_workflow_request(request_path, "workflow_request")
        job_root, _, _ = _job_scope(request)
        order = _dag(request)
        if request.get("manifest_path"):
            manifest_path = resolve_local_path(request["manifest_path"], require_exists=True)
        else:
            manifest_path = _registration_path_for(order[0], request, None)
        if manifest_path.parent.parent != job_root:
            raise WorkflowFailure("job_root_mismatch")
        registration = validate_job_manifest(manifest_path)["manifest"]
        root = job_root / "workflow-cache"
        entries: list[dict[str, Any]] = []
        if root.exists():
            if is_link_or_reparse(root) or not root.is_dir():
                raise WorkflowFailure("unsafe_cache_path")
            for path in sorted(root.glob("*.json")):
                summary: dict[str, Any] = {"cache_key": path.stem, "status": "invalid"}
                try:
                    if is_link_or_reparse(path) or not path.is_file() or not is_within(path.resolve(), job_root.resolve()):
                        raise CacheError("unsafe_cache_path")
                    value = load_json(path)
                    _schema(value, "workflow_cache_entry")
                    if value["cache_key"] != path.stem:
                        raise CacheError("cache_key_filename_mismatch")
                    if value["job_id"] != registration["job_id"]:
                        continue
                    if value["manifest_sha256"] != hashlib.sha256(canonical_json({
                        key: item for key, item in value.items() if key != "manifest_sha256"
                    })).hexdigest():
                        raise CacheError("cache_manifest_corrupt")
                    original_path = resolve_local_path(value["original_request_path"], require_exists=True)
                    if not is_within(original_path, job_root) or hash_file(original_path) != value["original_request_sha256"]:
                        raise CacheError("cache_original_request_invalid")
                    original_run_dir = original_path.parents[3]
                    if (original_run_dir.parent.name != "workflow-runs"
                            or original_run_dir.name != value["original_run_id"]
                            or original_path.parents[1].name != value["original_node_id"]):
                        raise CacheError("cache_execution_identity_invalid")
                    original_request = load_json(original_path)
                    signed = signature(command_kind=value["command_kind"], request=original_request, manifest_path=manifest_path)
                    from quality_control import assert_quality_consumable
                    assert_quality_consumable(manifest_path, stage_kind="source")
                    if signed is None or signed[0] != value["cache_key"] or signed[1] != value["key_material"]:
                        raise CacheError("cache_signature_stale")
                    state, valid_entry = lookup(job_root, value["cache_key"], value["key_material"], create_root=False)
                    if state != "hit" or valid_entry is None:
                        raise CacheError("cache_output_invalid")
                    _verify_completed(
                        {"command_kind": value["command_kind"]},
                        {"request_path": str(original_path), "request_sha256": value["original_request_sha256"],
                         "output_paths": value["output_paths"], "output_sha256": value["output_sha256"]},
                        manifest_path,
                    )
                    summary = {"cache_key": value["cache_key"], "status": "valid", "command_kind": value["command_kind"],
                        "source_sha256": value["source_sha256"], "original_run_id": value["original_run_id"],
                        "original_node_id": value["original_node_id"], "original_elapsed_ms": value["original_elapsed_ms"],
                        "output_paths": value["output_paths"], "output_sha256": value["output_sha256"]}
                except (CacheError, WorkflowFailure, WorkflowError, ContractError, OSError, ValueError, TypeError, KeyError) as error:
                    code = getattr(error, "code", "")
                    if code in {"quality_paused", "control_chain_invalid", "control_lock_held"}:
                        summary["status"] = "blocked"
                        summary["code"] = code
                entries.append(summary)
        print(json.dumps({"status": "complete", "code": "cache_inspected", "entries": entries}, ensure_ascii=False, sort_keys=True))
        return 0
    except (WorkflowFailure, WorkflowError, ContractError, OSError, ValueError, TypeError, KeyError) as error:
        print(json.dumps({"status": "rejected", "code": getattr(error, "code", "cache_inspect_failed"), "entries": []},
                         ensure_ascii=False, sort_keys=True))
        return 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    inspect_parser = commands.add_parser("inspect")
    inspect_parser.add_argument("--request", required=True, type=Path)
    args = parser.parse_args(argv)
    request_path = args.request if args.request.is_absolute() else Path.cwd() / args.request
    return inspect_request(request_path)


if __name__ == "__main__":
    raise SystemExit(main())
