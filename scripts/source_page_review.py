"""Validate explicitly attributed, page-level agent review evidence."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any, cast

from job_contract import ContractError, canonical_json, hash_file, load_json, resolve_local_path, sha256_bytes


def _invalid(message: str, *, changed: bool = False) -> ContractError:
    return ContractError("page_review_changed" if changed else "page_review_invalid", message)


def _need(condition: bool, message: str, *, changed: bool = False) -> None:
    if not condition:
        raise _invalid(message, changed=changed)


def _exact_keys(value: Any, keys: set[str], message: str) -> dict[str, Any]:
    _need(isinstance(value, dict) and set(value) == keys, message)
    return value


def validate_page_review(path: Path, declared_sha256: str, reviewer_id: str, candidate: dict[str, Any],
                         candidate_manifest: Path, outputs: dict[str, Path], cards: list[dict[str, Any]],
                         job: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Validate page evidence against the current candidate, job, committed images and open cards."""
    try:
        evidence_path = resolve_local_path(str(path), require_exists=True)
        _need(bool(re.fullmatch(r"[0-9a-f]{64}", declared_sha256)), "Declared evidence SHA256 is invalid.")
        actual_evidence_sha = hash_file(evidence_path)
        _need(actual_evidence_sha == declared_sha256, "Page review evidence SHA256 changed.", changed=True)
        evidence = load_json(evidence_path)
        top_keys = {"schema_version", "job_id", "input_identity", "standard_id", "edition", "source_sha256",
                    "candidate_stage_manifest_sha256", "reviewer", "test_only", "human_reviewed",
                    "professional_signoff", "pages"}
        _exact_keys(evidence, top_keys, "Page review evidence has missing or additional fields.")
        _need(evidence.get("schema_version") == "1.0", "Page review schema_version must be 1.0.")
        _need(all(evidence.get(k) == candidate.get(k) == job.get(k)
                  for k in ("job_id", "input_identity", "standard_id", "edition")),
             "Page review job, identity, standard, or edition does not match the candidate and registration.")
        source_sha = candidate.get("source", {}).get("sha256")
        _need(evidence.get("source_sha256") == source_sha == job.get("source_sha256"),
             "Page review source SHA256 does not match the candidate and registration.")
        candidate_path = resolve_local_path(str(candidate_manifest), require_exists=True)
        candidate_sha = hash_file(candidate_path)
        _need(evidence.get("candidate_stage_manifest_sha256") == candidate_sha,
             "Candidate stage manifest changed since page review evidence was recorded.", changed=True)
        reviewer = _exact_keys(evidence.get("reviewer"), {"kind", "id"}, "Reviewer must contain exactly kind and id.")
        _need(reviewer.get("kind") == "agent" and reviewer.get("id") == reviewer_id and bool(reviewer_id.strip()),
             "Reviewer kind or id does not match the request.")
        input_kind = candidate.get("input_kind")
        execution_kind = candidate.get("producer", {}).get("execution_kind")
        expected_test_only = input_kind == "synthetic" or execution_kind == "controlled_test"
        _need((input_kind, execution_kind) in {("synthetic", "actual_local"), ("synthetic", "controlled_test"),
                                               ("user_provided", "actual_local")},
             "Candidate input provenance is invalid or mixes controlled tests with real sources.")
        _need(type(evidence.get("test_only")) is bool and evidence["test_only"] is expected_test_only,
             "test_only must exactly reflect the candidate input and producer provenance.")
        _need(evidence.get("human_reviewed") is False and evidence.get("professional_signoff") is False,
             "Agent page evidence cannot assert human review or professional signoff.")
        pages = evidence.get("pages")
        _need(isinstance(pages, list) and bool(pages), "Page review must contain at least one page record.")
        pages = cast(list[dict[str, Any]], pages)
        candidate_pages = {p["pdf_page"]: p for p in candidate.get("pages", []) if isinstance(p, dict) and isinstance(p.get("pdf_page"), int)}
        blocks_by_id = {b["block_id"]: b for b in candidate.get("blocks", []) if isinstance(b, dict) and isinstance(b.get("block_id"), str)}
        reviewable_cards = [c for c in cards if isinstance(c, dict) and c.get("category") == "page_evidence_unavailable" and c.get("status") == "open"]
        seen_pages: set[int] = set()
        seen_blocks: set[str] = set()
        resolved: list[int] = []
        unresolved: list[int] = []
        blocked: set[str] = set()
        page_reports: list[dict[str, Any]] = []
        for page_record in pages:
            page_record = _exact_keys(page_record, {"pdf_page", "image_path", "image_sha256", "card_id", "card_sha256", "page_observation", "blocks"},
                                      "Page record has missing or additional fields.")
            page_no = page_record.get("pdf_page")
            _need(type(page_no) is int and page_no in candidate_pages and page_no not in seen_pages,
                 "Page records must name unique pages present in the candidate.")
            page_no = cast(int, page_no)
            seen_pages.add(page_no)
            page = candidate_pages[page_no]
            rel_image = page.get("image_path")
            _need(isinstance(rel_image, str) and rel_image in outputs, "Candidate page has no committed image output.")
            rel_image = cast(str, rel_image)
            image_path = resolve_local_path(str(outputs[rel_image]), require_exists=True)
            declared_image = resolve_local_path(str(page_record.get("image_path")), require_exists=True)
            image_sha = page.get("image_sha256")
            _need(declared_image == image_path and page_record.get("image_sha256") == image_sha and hash_file(image_path) == image_sha,
                 "Reviewed image is not the current committed candidate page image.", changed=True)
            matching_cards = []
            expected_ids = list(page.get("block_ids", []))
            for card in reviewable_cards:
                locs = card.get("source_locations", [])
                if (card.get("category") == "page_evidence_unavailable" and card.get("status") == "open"
                        and len(locs) == 1 and locs[0].get("pdf_page") == page_no
                        and card.get("affected_block_ids") == expected_ids):
                    matching_cards.append(card)
            _need(len(matching_cards) == 1, "Current open page-evidence card is missing, ambiguous, or covers different blocks.")
            card = matching_cards[0]
            _need(page_record.get("card_id") == card.get("card_id") and
                  page_record.get("card_sha256") == sha256_bytes(canonical_json(card)),
                 "Page review card identity or canonical card hash does not match the current open card.", changed=True)
            _need(isinstance(page_record.get("page_observation"), str) and page_record["page_observation"].strip(),
                 "Page observation must be non-empty.")
            _need(page.get("text_status") == "low_confidence" and page.get("warnings") == ["below_minimum_confidence"],
                 "Only low_confidence pages with exactly below_minimum_confidence may be released.")
            expected_block_ids = set(expected_ids)
            _need(bool(expected_ids) and len(expected_ids) == len(expected_block_ids) and all(bid in blocks_by_id and blocks_by_id[bid].get("source", {}).get("pdf_page") == page_no for bid in expected_block_ids),
                 "Candidate page block list is invalid or crosses pages.")
            block_records = page_record.get("blocks")
            _need(isinstance(block_records, list), "Page blocks must be an array.")
            block_records = cast(list[dict[str, Any]], block_records)
            local_ids: set[str] = set()
            dispositions: dict[str, str] = {}
            out_blocks: list[dict[str, Any]] = []
            for item in block_records:
                _need(isinstance(item, dict) and {"block_id", "text_sha256", "disposition", "note"} <= set(item)
                      and set(item) <= {"block_id", "text_sha256", "disposition", "note", "display_text"},
                      "Block record has missing or additional fields.")
                bid = item.get("block_id")
                _need(isinstance(bid, str) and bid in expected_block_ids and bid not in local_ids and bid not in seen_blocks,
                     "Review block IDs must uniquely cover blocks on this page without crossing pages.")
                bid = cast(str, bid)
                local_ids.add(bid); seen_blocks.add(bid)
                source_text = cast(str, blocks_by_id[bid].get("original_text"))
                _need(item.get("text_sha256") == sha256_bytes(source_text.encode("utf-8")), "Reviewed block text hash differs from current candidate text.", changed=True)
                disposition = item.get("disposition")
                _need(disposition in {"matched", "layout_only", "nontext", "unresolved"}, "Unsupported block disposition.")
                disposition = cast(str, disposition)
                _need(isinstance(item.get("note"), str) and item["note"].strip(), "Every block disposition requires a non-empty note.")
                if disposition == "matched":
                    _need("display_text" not in item or item.get("display_text") == source_text,
                         "matched disposition cannot alter candidate text.")
                elif "display_text" in item:
                    _need(isinstance(item["display_text"], str), "display_text must be a string when present.")
                dispositions[bid] = disposition
                out = {"block_id": bid, "text_sha256": item["text_sha256"], "disposition": disposition, "note": item["note"]}
                if "display_text" in item: out["display_text"] = item["display_text"]
                out_blocks.append(out)
                if disposition in {"layout_only", "nontext", "unresolved"}: blocked.add(bid)
            _need(local_ids == expected_block_ids, "Review must cover every candidate block on the page exactly once.")
            page_resolved = not any(value == "unresolved" for value in dispositions.values())
            (resolved if page_resolved else unresolved).append(page_no)
            page_reports.append({"pdf_page": page_no, "image_path": str(image_path), "image_sha256": image_sha,
                                 "card_id": card["card_id"], "card_sha256": page_record["card_sha256"],
                                 "page_observation": page_record["page_observation"], "resolved": page_resolved, "blocks": out_blocks})
        inputs = [{"role": "page_review", "path": str(evidence_path), "sha256": actual_evidence_sha}]
        for page_report in page_reports:
            inputs.append({"role": f"page_review:image:{page_report['pdf_page']}", "path": page_report["image_path"], "sha256": page_report["image_sha256"]})
        report = {"schema_version": "1.0", "reviewer": {"kind": "agent", "id": reviewer_id}, "test_only": expected_test_only,
                  "human_reviewed": False, "professional_signoff": False, "source_complete": False,
                  "source_sha256": source_sha, "candidate_stage_manifest_sha256": candidate_sha,
                  "resolved_pages": sorted(resolved), "unresolved_pages": sorted(unresolved),
                  "blocked_block_ids": sorted(blocked), "pages": page_reports}
        return report, inputs
    except ContractError as error:
        if error.code in {"page_review_invalid", "page_review_changed"}:
            raise
        raise _invalid(f"Page review validation failed: {error.code}.", changed=error.code.endswith(("changed", "mismatch"))) from error
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as error:
        raise _invalid("Page review evidence or candidate structure is invalid.") from error
