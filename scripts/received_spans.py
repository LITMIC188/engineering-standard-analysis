"""Reconcile received requirement notes with the original matrix and its frozen quotes."""

from __future__ import annotations

from itertools import chain
from pathlib import PurePosixPath
from typing import Any

from job_contract import canonical_json, sha256_bytes
from workflow_contract import WorkflowError


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise WorkflowError("received_span_mismatch", message)


def _index(rows: list[dict[str, Any]], key: str) -> dict[str, dict[str, Any]]:
    indexed = {row[key]: row for row in rows}
    _require(len(indexed) == len(rows) and all(isinstance(i, str) and i for i in indexed),
             "Source, locator and requirement identifiers must each be unique.")
    return indexed


def _span(span: dict[str, Any], locator: dict[str, Any], default_block: str,
          blocks: dict[str, dict[str, Any]], sequence: int, source_hash: str,
          physical_pages: int) -> dict[str, Any]:
    block_id = span.get("block_id", default_block)
    _require(block_id in blocks and block_id == locator["frozen_block_id"], "Frozen block differs.")
    original = blocks[block_id]
    page = locator["page"]
    _require(type(page) is int and 1 <= page <= physical_pages
             and original["source"]["pdf_page"] == span["source"]["pdf_page"] == page
             and original["source"]["sha256"] == span["source"]["sha256"] == source_hash,
             "A quotation belongs to another source or physical page.")
    quote, text = span["quote"], original["original_text"]
    start, end = locator["frozen_start"], locator["frozen_end"]
    _require(type(start) is int and type(end) is int and 0 <= start < end <= len(text)
             and sequence == locator["sequence"] == span["sequence"]
             and quote == text[start:end], "Frozen quotation, range or order differs.")
    if "start" in span or "end" in span:
        _require(span.get("start") == start and span.get("end") == end, "Matrix offsets differ.")
    else:
        _require(text.find(quote) == start and text.find(quote, start + 1) < 0,
                 "A legacy quotation without offsets must be unique within its frozen block.")
    digest = sha256_bytes(quote.encode("utf-8"))
    _require(digest == locator["quote_sha256"], "Frozen quotation fingerprint differs.")
    return {"block_id": block_id, "start": start, "end": end, "pdf_page": page, "quote_sha256": digest}


def validate_received_items(*, source_sha256: str, standard_id: str, edition: str, physical_pages: int,
                            scope_files: dict[str, str], matrix: dict[str, Any], clauses: dict[str, Any],
                            locator_package: dict[str, Any]) -> list[dict[str, Any]]:
    for document in (matrix, clauses):
        _require(document["standard_id"] == standard_id and document["edition"] == edition,
                 "The frozen evidence belongs to a different standard or edition.")
    _require(clauses["source"]["sha256"] == source_sha256 == locator_package["source_sha256"],
             "Frozen source PDF identity differs.")
    blocks = _index(clauses["blocks"], "block_id")
    rows = _index(matrix["requirements"], "requirement_id")
    locations = _index(locator_package["requirements"], "requirement_id")
    spans_in_matrix = (span for row in rows.values() for span in row["source_spans"])
    for entry in chain(rows.values(), blocks.values(), spans_in_matrix):
        source = entry.get("source", {})
        _require(source.get("standard_id", standard_id) == standard_id and source.get("edition", edition) == edition,
                 "A requirement, quotation or frozen block declares another standard or edition.")
    _require(bool(rows) and rows.keys() == locations.keys(), "The complete requirement sets differ.")
    notes = {path for path in scope_files if PurePosixPath(path).parent.name == "04_要求" and path.endswith(".md")}
    _require(len(notes) == len(rows) and notes == {x["note"] for x in locations.values()},
             "Received requirement notes and matrix have different scopes.")
    items = []
    for rid, row in sorted(rows.items()):
        loc = locations[rid]
        note = loc["note"]
        _require(PurePosixPath(note).stem == rid and scope_files[note] == loc["note_sha256"]
                 and row["source"]["sha256"] == source_sha256 and row["review_status"] == "draft"
                 and type(row["source"]["pdf_page"]) is int and 1 <= row["source"]["pdf_page"] <= physical_pages
                 and loc["clause"] == row["clause_id"], "Requirement note, source or clause differs.")
        _require(bool(row["source_spans"]) and len(row["source_spans"]) == len(loc["spans"]),
                 "A requirement lost a frozen quotation.")
        spans = [_span(span, point, row["block_id"], blocks, seq, source_sha256, physical_pages)
                 for seq, (span, point) in enumerate(zip(row["source_spans"], loc["spans"], strict=True), 1)]
        digest = sha256_bytes(canonical_json({"matrix_row": row, "note_sha256": scope_files[note], "spans": spans}))
        requirement = {"requirement_id": rid, "risk_tier": row.get("risk_tier", "unknown"),
                       "requirement_level": row["requirement_level"], "applicability": row.get("applicability", "unknown")}
        items.append({"item_id": rid, "content_sha256": digest, "requirement_id": rid, "note": note,
                      "note_sha256": scope_files[note], "spans": spans, "requirement_level": row["requirement_level"],
                      "clause_id": row["clause_id"], "content": {"requirements": [requirement],
                      "source_blocks": [{"block_id": s["block_id"], "pdf_page": s["pdf_page"]} for s in spans]}})
    _require(sum(len(x["spans"]) for x in items) == locator_package["frozen_spans_verified"],
             "Received quote count differs from the frozen inventory.")
    return items
