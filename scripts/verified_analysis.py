"""Load and re-verify a frozen source evidence package for full analysis."""
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import local_parser
import verify_source


_PACKAGE_FIELDS = {"schema_version", "evidence"}
_EVIDENCE_FIELDS = {
    "clauses", "extraction", "checklist", "source_review", "article",
    "inventory", "heading_registry", "verified_source",
}
_KINDS = ("pages", "chapters", "normative_annexes", "tables", "figures", "references")


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_pairs)


def _canonical_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _same_path(left: Any, right: Path) -> bool:
    if not isinstance(left, str) or not left:
        return False
    try:
        return os.path.normcase(str(Path(left).resolve(strict=False))) == os.path.normcase(str(right.resolve(strict=False)))
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def _reference(package_path: Path, name: str, ref: Any) -> tuple[Path, str]:
    if not isinstance(ref, dict) or set(ref) != {"path", "sha256"}:
        raise ValueError(f"invalid evidence reference: {name}")
    raw_path, expected = ref.get("path"), ref.get("sha256")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError(f"evidence path required: {name}")
    if not isinstance(expected, str) or len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
        raise ValueError(f"invalid evidence SHA256: {name}")
    path = Path(raw_path)
    if not path.is_absolute():
        path = package_path.parent / path
    path = path.resolve(strict=True)
    actual = _file_hash(path)
    if actual != expected:
        raise ValueError(f"evidence SHA256 mismatch: {name}")
    return path, actual


def _dependency(path: Path) -> dict[str, str]:
    return {"path": str(path.resolve()), "sha256": _file_hash(path)}


def verify_source_package(package_path: str | Path, clauses_path: str | Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the parser document only after re-verifying every frozen source input."""
    package_file = Path(package_path).resolve(strict=True)
    package = _read_json(package_file)
    if not isinstance(package, dict) or set(package) != _PACKAGE_FIELDS:
        raise ValueError("source verification package has unknown or missing fields")
    if package.get("schema_version") != "1.0":
        raise ValueError("unsupported source verification package schema_version")
    evidence = package.get("evidence")
    if not isinstance(evidence, dict) or set(evidence) != _EVIDENCE_FIELDS:
        raise ValueError("source verification evidence has unknown or missing fields")

    resolved: dict[str, Path] = {}
    dependencies = [_dependency(package_file)]
    for name in sorted(_EVIDENCE_FIELDS):
        path, _ = _reference(package_file, name, evidence[name])
        resolved[name] = path
        dependencies.append(_dependency(path))

    cli_clauses = Path(clauses_path).resolve(strict=True)
    if not _same_path(str(resolved["clauses"]), cli_clauses):
        raise ValueError("source verification clauses path differs from --clauses")

    clauses = _read_json(resolved["clauses"])
    extraction = _read_json(resolved["extraction"])
    checklist = _read_json(resolved["checklist"])
    source_review = _read_json(resolved["source_review"])
    inventory = _read_json(resolved["inventory"])
    heading_registry = _read_json(resolved["heading_registry"])
    frozen = _read_json(resolved["verified_source"])
    if not isinstance(clauses, dict) or not isinstance(extraction, dict):
        raise ValueError("clauses and extraction must be JSON objects")
    if not isinstance(checklist, list) or not isinstance(inventory, dict):
        raise ValueError("checklist and inventory have invalid shape")
    if any(name not in inventory or not isinstance(inventory[name], list) for name in _KINDS):
        raise ValueError("source inventory must explicitly contain every inventory domain")
    if not isinstance(heading_registry, dict) or not isinstance(frozen, dict):
        raise ValueError("heading registry and verified source must be JSON objects")

    source = clauses.get("source", {})
    source_file = source.get("file") if isinstance(source, dict) else None
    if not isinstance(source_file, str) or not source_file:
        raise ValueError("clauses source file is required")
    source_path = Path(source_file).resolve(strict=True)
    dependencies.append(_dependency(source_path))
    source_document = local_parser.extract_document(source_path)

    if extraction.get("kind") != "raw_ocr":
        raise ValueError("frozen OCR analysis requires extraction.kind=raw_ocr")
    if source_document.get("format") != "pdf":
        raise ValueError("raw OCR source verification requires a PDF source")
    pages = extraction.get("pages")
    if not isinstance(pages, list):
        raise ValueError("OCR extraction pages must be a list")
    page_keys = [(p.get("page_kind"), p.get("locator")) for p in pages if isinstance(p, dict)]
    if len(page_keys) != len(pages) or len(set(page_keys)) != len(page_keys):
        raise ValueError("OCR extraction has missing or duplicate page identities")
    image_reviews = extraction.get("page_image_reviews")
    if not isinstance(image_reviews, list):
        raise ValueError("OCR page image reviews must be a list")
    review_pages = [r.get("page") for r in image_reviews if isinstance(r, dict)]
    if len(review_pages) != len(image_reviews) or len(set(review_pages)) != len(review_pages):
        raise ValueError("OCR extraction has missing or duplicate page image reviews")
    raw_artifact = extraction.get("raw_ocr_artifact")
    if not isinstance(raw_artifact, str) or not raw_artifact:
        raise ValueError("OCR extraction raw_ocr_artifact is required")
    raw_path = Path(raw_artifact).resolve(strict=True)
    if _file_hash(raw_path) != extraction.get("raw_ocr_sha256"):
        raise ValueError("raw OCR artifact SHA256 mismatch")
    dependencies.append(_dependency(raw_path))
    source_pages = [p.get("page") for p in source_document.get("pages", [])
                    if p.get("page_kind") == "pdf"]
    if extraction.get("physical_page_count") != len(source_pages):
        raise ValueError("OCR physical_page_count does not match local PDF re-extraction")
    if set(review_pages) != set(source_pages):
        raise ValueError("OCR page image reviews do not match the complete PDF page inventory")
    for record in image_reviews:
        image = record.get("image_file")
        if not isinstance(image, str) or not image:
            raise ValueError("OCR page image path is required")
        image_path = Path(image).resolve(strict=True)
        if _file_hash(image_path) != record.get("image_sha256"):
            raise ValueError(f"OCR page image SHA256 mismatch: page {record.get('page')}")
        review = record.get("review_record")
        if not isinstance(review, dict) or not all(
            isinstance(review.get(field), str) and review[field].strip()
            for field in ("reviewer", "reviewed_at", "approval_evidence")
        ):
            raise ValueError(f"OCR page {record.get('page')} lacks a complete review record")
        dependencies.append(_dependency(image_path))

    result = verify_source.verify_source(
        clauses, extraction, checklist, source_review,
        str(resolved["article"]), expected_inventory=inventory,
        heading_registry=heading_registry,
        heading_registry_path=str(resolved["heading_registry"]),
    )
    if result.get("review_status") != "source_checked" or result.get("source_complete") is not True:
        raise ValueError("source verification did not produce a complete source_checked result")

    frozen_article_value = frozen.get("article_path")
    if not isinstance(frozen_article_value, str) or not frozen_article_value:
        raise ValueError("verified source article path is missing")
    frozen_article_path = Path(frozen_article_value).resolve(strict=True)
    frozen_article_hash = _file_hash(frozen_article_path)
    dependencies.append(_dependency(frozen_article_path))
    frozen_registry_value = frozen.get("heading_registry_path")
    if "heading_registry_path" in frozen:
        if not isinstance(frozen_registry_value, str) or not frozen_registry_value:
            raise ValueError("verified source heading registry path is invalid")
        frozen_registry_path = Path(frozen_registry_value).resolve(strict=True)
        frozen_registry = _read_json(frozen_registry_path)
        if _canonical_hash(frozen_registry) != frozen.get("heading_registry_sha256"):
            raise ValueError("verified source snapshot heading registry file hash mismatch")
        dependencies.append(_dependency(frozen_registry_path))

    frozen_hash = _canonical_hash(clauses)
    checks = (
        (frozen.get("schema_version") == "1.0", "verified source schema mismatch"),
        (frozen.get("review_status") == "source_checked" and frozen.get("source_complete") is True,
         "verified source snapshot is not source_checked"),
        (_same_path(frozen.get("source_file"), source_path), "verified source snapshot file mismatch"),
        (frozen.get("source_sha256") == source.get("sha256"), "verified source snapshot SHA256 mismatch"),
        (frozen.get("clauses_sha256") == frozen_hash, "verified source clauses hash mismatch"),
        (frozen.get("article_sha256") == _file_hash(resolved["article"]), "verified source article hash mismatch"),
        (frozen_article_hash == frozen.get("article_sha256"), "verified source snapshot article hash mismatch"),
        (frozen.get("heading_registry_sha256") == _canonical_hash(heading_registry),
         "verified source heading registry hash mismatch"),
        (frozen.get("checklist") == checklist, "verified source checklist mismatch"),
        (frozen.get("expected_inventory") == inventory, "verified source inventory mismatch"),
        (frozen.get("source_review") == source_review, "verified source review record mismatch"),
        (frozen.get("blockers") == [], "verified source snapshot blockers must be an empty list"),
    )
    for valid, message in checks:
        if not valid:
            raise ValueError(message)
    # Re-verification above establishes source provenance. The reviewed extraction
    # supplies the page text used for requirements and complete-page coverage.
    document = dict(source_document)
    document.update({
        "pages": extraction["pages"],
        "complete": extraction.get("complete") is True,
        "warnings": extraction.get("warnings", []),
        "parser": "verified_ocr_import",
        "_esa_verified_clauses": True,
    })
    if document.get("sha256") != source.get("sha256") or not _same_path(document.get("file"), source_path):
        raise ValueError("reparsed source identity differs from verified clauses")
    # build_requirements uses exact serialized source identity; retain that canonical
    # value after path-equivalence has been established by the source verifier.
    document["file"] = source_file

    metadata = {
        "package_path": str(package_file),
        "package_sha256": _file_hash(package_file),
        "review_status": result["review_status"],
        "source_complete": result["source_complete"],
        "source_sha256": result["source_sha256"],
        "source_review_is_professional_approval": False,
        "dependencies": sorted({(d["path"], d["sha256"]) for d in dependencies}),
    }
    metadata["dependencies"] = [
        {"path": path, "sha256": digest} for path, digest in metadata["dependencies"]
    ]
    return document, metadata
