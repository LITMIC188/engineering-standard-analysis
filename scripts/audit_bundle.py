"""Render source-bound audit packages into a safe Obsidian staging bundle."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any, Sequence

from draft_articles import load_articles_stage
from job_contract import ContractError, canonical_json, hash_file, is_link_or_reparse, is_within, load_json, resolve_local_path
from json_io import configure_utf8_output
from requirements_draft import load_requirements_stage
from sampling import load_sampling_stage
from workflow_contract import (WorkflowError, build_workflow_stage_record, commit_workflow_stage,
    load_workflow_request, resolve_workflow_stage_directory, validate_workflow_document,
    validate_workflow_job, validate_workflow_stage)


EXIT = {"complete": 0, "blocked": 2, "rejected": 3, "conflict": 4}
SOURCE_ONLY_CHINESE_LANGS = {"zh", "zh-cn", "zh-hans", "zh-hant", "zh-tw", "zh-hk", "zh-sg", "zh-mo",
    "中文", "chinese"}


def _say(status: str, code: str, files: list[str] | None = None, message: str = "") -> int:
    print(json.dumps({"status":status,"code":code,"output_files":files or [],
        "next_steps":[] if status == "complete" else ([message] if message else ["Resolve the reported issue and retry with a new stage_id."])},
        ensure_ascii=False, sort_keys=True))
    return EXIT[status]


def _identity(value: dict[str, Any], manifest: dict[str, Any]) -> None:
    for key in ("job_id", "input_identity", "standard_id", "edition", "source_sha256"):
        if value.get(key) != manifest.get(key):
            raise WorkflowError("upstream_identity_mismatch", f"An upstream stage differs in {key}.")


def _requirements_source_blocks(requirements: list[dict[str,Any]], identity: dict[str,Any], *,
                               allow_controlled_test: bool) -> dict[str,dict[str,Any]]:
    blocks:dict[str,dict[str,Any]]={}
    for loaded in requirements:
        roles={item["role"]:item["path"] for item in loaded["stage"]["manifest"]["inputs"]}
        task_manifest=roles.get("task_stage_manifest")
        if not isinstance(task_manifest,str):
            raise WorkflowError("requirements_source_scope_missing","A typed requirements stage is missing its bound export task.")
        task_stage=validate_workflow_stage(Path(task_manifest),expected_stage_type="requirements_export",
                                           allow_controlled_test=allow_controlled_test)
        task=load_json(task_stage["output_paths"]["task.json"])
        _identity(task,identity)
        if task.get("source_mode")!=loaded["requirements"].get("source_mode"):
            raise WorkflowError("requirements_source_scope_mismatch","Requirements output and bound task disagree on ready or pending-review scope.")
        for block in task.get("blocks",[]):
            block_id=block.get("block_id")
            if not isinstance(block_id,str) or not isinstance(block.get("original_text"),str) or not isinstance(block.get("source"),dict):
                raise WorkflowError("requirements_source_scope_invalid","A bound requirements task contains an invalid source block.")
            previous=blocks.get(block_id)
            if previous is not None and not _same_source_block(previous,block):
                raise WorkflowError("source_block_identity_conflict","A source block ID resolves to different contents across requirements tasks.")
            blocks[block_id]=block
    return blocks


def _sha(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def _same_source_block(left:dict[str,Any], right:dict[str,Any])->bool:
    return (left.get("block_id")==right.get("block_id") and
        left.get("original_text")==right.get("original_text") and
        canonical_json(left.get("source"))==canonical_json(right.get("source")))


def _is_supported_chinese_lang(value:Any)->bool:
    return isinstance(value,str) and value.strip().lower() in SOURCE_ONLY_CHINESE_LANGS


def _source_only_semantic_basis(articles:dict[str,Any], articles_stage_manifest_path:Path|None,
                                articles_stage_manifest_sha256:str|None, scope_block_ids:set[str],
                                professional_source_blocks:dict[str,dict[str,Any]]|None=None,
                                typed_source_modes:dict[str,str]|None=None) -> dict[str,Any]|None:
    """Return reproducible semantic N/A evidence for a fully Chinese, untranslated articles stage."""
    report=articles["report"]
    report_rows=report.get("blocks",[])
    source_blocks=articles.get("blocks",[])
    report_ids=[row.get("block_id") for row in report_rows if isinstance(row,dict)]
    source_ids=[block.get("block_id") for block in source_blocks if isinstance(block,dict)]
    languages={str(block.get("source_lang","")).strip().lower() for block in source_blocks if isinstance(block,dict)}
    if (articles_stage_manifest_path is None or not isinstance(articles_stage_manifest_sha256,str) or
        report.get("status")!="complete" or report.get("translation_required") is not False or
        not report_rows or len(report_ids)!=len(report_rows) or len(set(report_ids))!=len(report_ids) or
        set(report_ids)!=set(source_ids) or len(source_ids)!=len(source_blocks) or
        not languages or not all(_is_supported_chinese_lang(lang) for lang in languages) or
        any(row.get("translation_status")!="not_required" for row in report_rows) or
        not scope_block_ids):
        return None
    article_scope=scope_block_ids.intersection(set(report_ids))
    professional_scope=scope_block_ids.difference(set(report_ids))
    if article_scope and not article_scope.issubset(set(report_ids)):
        return None
    professional_source_blocks=professional_source_blocks or {}
    typed_source_modes=typed_source_modes or {}
    professional_rows=[]
    for block_id in sorted(professional_scope):
        block=professional_source_blocks.get(block_id)
        lang=str(block.get("source_lang","")).strip().lower() if isinstance(block,dict) else ""
        if (block is None or typed_source_modes.get(block_id)!="pending_review" or
            not _is_supported_chinese_lang(lang) or
            not isinstance(block.get("original_text"),str)):
            return None
        professional_rows.append({"block_id":block_id,"source_mode":"pending_review","source_lang":lang,
            "source_lang_sha256":hashlib.sha256(lang.encode("utf-8")).hexdigest(),
            "source_content_sha256":hashlib.sha256(block["original_text"].encode("utf-8")).hexdigest()})
    report_path=articles["output_paths"].get("translation-report.json")
    if report_path is None or not report_path.is_file():
        return None
    return {"articles_stage_manifest_path":str(articles_stage_manifest_path.resolve()),
        "articles_stage_manifest_sha256":articles_stage_manifest_sha256,
        "articles_report_sha256":hash_file(report_path),"source_langs":sorted(languages),
        "translation_required":False,"translation_status":"not_required",
        "articles_scope_block_ids":sorted(report_ids),"scope_block_ids":sorted(scope_block_ids),
        "professional_source_only_block_ids":[row["block_id"] for row in professional_rows],
        "professional_source_only_blocks":professional_rows}


def _item_source_only_semantic_basis(full_basis:dict[str,Any], articles:dict[str,Any],
                                     scope_block_ids:set[str]) -> dict[str,Any]:
    """Project full package applicability evidence into stable, item-local evidence."""
    article_scope=sorted(scope_block_ids.intersection(full_basis["articles_scope_block_ids"]))
    article_blocks={block["block_id"]:block for block in articles.get("blocks",[])
        if isinstance(block,dict) and isinstance(block.get("block_id"),str)}
    professional_rows=[row for row in full_basis["professional_source_only_blocks"]
        if row["block_id"] in scope_block_ids]
    source_langs={str(article_blocks[block_id].get("source_lang","")).strip().lower()
        for block_id in article_scope if block_id in article_blocks}
    source_langs.update(row["source_lang"] for row in professional_rows)
    return {"source_langs":sorted(source_langs),"translation_required":False,
        "translation_status":"not_required","articles_scope_block_ids":article_scope,
        "scope_block_ids":sorted(scope_block_ids),
        "professional_source_only_block_ids":[row["block_id"] for row in professional_rows],
        "professional_source_only_blocks":professional_rows}


def _exception(exception_type:str, *, details:dict[str,Any], item_ids:Sequence[str], requirement_ids:Sequence[str],
               status:str, evidence_hashes:list[str]) -> dict[str,Any]:
    scope={"type":exception_type,"details":details,"affected_item_ids":sorted(set(item_ids)),
        "affected_requirement_ids":sorted(set(requirement_ids)),"status":status,
        "evidence_refs":[{"kind":"bundle_dependency","sha256":digest} for digest in sorted(set(evidence_hashes))]}
    return {"exception_id":"EXC-"+_sha(scope)[:24],**scope,"content_sha256":_sha(scope)}


def _frontmatter(values: dict[str, Any]) -> str:
    lines = ["---"]
    for key, value in values.items():
        if isinstance(value, list):
            lines.append(f"{key}: [{', '.join(json.dumps(v, ensure_ascii=False) for v in value)}]")
        else:
            lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    lines.extend(["---", ""])
    return "\n".join(lines)


def _make_packages(job: dict[str, Any], articles: dict[str, Any], requirements: list[dict[str, Any]],
                   sampling: dict[str, Any], optional_reports: list[dict[str, Any]],
                   evidence_hashes: list[str], page_images: dict[int,str] | None = None,
                   attachments: list[dict[str,str]] | None = None,
                   source_blocks: dict[str,dict[str,Any]] | None = None,
                   quality_epoch: str | None = None, articles_stage_manifest_path:Path|None=None,
                   articles_stage_manifest_sha256:str|None=None) -> tuple[dict[str, Any], dict[str, Any], dict[str, bytes]]:
    manifest = job["manifest"]
    raw_rows = [row for loaded in requirements for row in loaded["requirements"]["requirements"]]
    grouped: dict[str,list[dict[str,Any]]]={}
    for row in raw_rows: grouped.setdefault(row["requirement_id"],[]).append(row)
    conflicts=[]
    req_rows=[]
    for requirement_id,duplicates in sorted(grouped.items()):
        distinct={canonical_json(item) for item in duplicates}
        if len(distinct)>1:
            conflicts.append({"identity":requirement_id,"reason":"same_identity_different_content",
                "content_hashes":sorted(_sha(item) for item in duplicates),
                "affected_item_ids":sorted({item_id for row in duplicates for item_id in row["test_item_ids"]}),
                "affected_requirement_ids":[requirement_id]})
        else: req_rows.append(duplicates[0])
    item_owners: dict[str,dict[str,Any]]={}
    for row in req_rows:
        for item_id in row["test_item_ids"]:
            item_owners.setdefault(item_id,{})[row["requirement_id"]]=row
    ambiguous_items={item_id:owners for item_id,owners in item_owners.items() if len(owners)>1}
    for item_id,owners in sorted(ambiguous_items.items()):
        conflicts.append({"identity":item_id,"reason":"test_item_id_ambiguous_requirement",
            "content_hashes":sorted(_sha({"requirement_id":req_id,"requirement":row}) for req_id,row in owners.items()),
            "affected_item_ids":[item_id],"affected_requirement_ids":sorted(owners)})
    if ambiguous_items:
        req_rows=[row for row in req_rows if not set(row["test_item_ids"]).intersection(ambiguous_items)]
    by_topic: dict[str, list[dict[str, Any]]] = {}
    for row in req_rows:
        topic = row["topic_id"]
        by_topic.setdefault(topic, []).append(row)
    packages: list[dict[str, Any]] = []
    identity_entries: list[dict[str, Any]] = []
    files: dict[str, bytes] = {}
    semantic_reports_present=any(report.get("_check_kind")=="semantic" for report in optional_reports)
    page_images=page_images or {}
    attachments=attachments or []
    block_map: dict[str,dict[str,Any]]={block["block_id"]:block for block in articles["blocks"]}
    typed_source_modes:dict[str,str]={}
    for loaded in requirements:
        mode=loaded["requirements"].get("source_mode")
        if mode not in {"ready","pending_review"}:
            raise WorkflowError("requirements_source_scope_missing","Typed requirements are missing their validated source_mode.")
        for row in loaded["requirements"]["requirements"]:
            block_id=row["block_id"]
            previous_mode=typed_source_modes.get(block_id)
            if previous_mode is not None and previous_mode!=mode:
                raise WorkflowError("source_block_identity_conflict","The same source block is bound to inconsistent source modes.")
            typed_source_modes[block_id]=mode
    for block_id,block in (source_blocks or {}).items():
        if block_id in block_map and not _same_source_block(block_map[block_id],block):
            raise WorkflowError("source_block_identity_conflict","A requirements source block differs from the ordinary articles block with the same ID.")
        if block_id not in block_map:
            block_map[block_id]=block
    source_pages=sorted({block_map.get(span["block_id"],{}).get("source",{}).get("pdf_page")
        for row in req_rows for span in row["source_spans"] if block_map.get(span["block_id"],{}).get("source",{}).get("pdf_page")})
    source_index=["# Source locator index", "", f"Standard: `{manifest['standard_id']}` · Edition: `{manifest['edition']}`",
        f"Source SHA256: `{manifest['source_sha256']}`", f"Source file: `{manifest['source_pdf']}`", "",
        "Page-level citations refer to the registered local source and retain block spans in each package note.", ""]
    source_index.extend(f"## page-{page}\n\nSource: `{manifest['source_pdf']}#page={page}`" for page in source_pages)
    files["staging/source-index.md"]=("\n\n".join(source_index)+"\n").encode("utf-8")
    input_kind = articles["report"]["input_kind"]
    if sampling["input_kind"]!=input_kind or any(item["requirements"]["input_kind"]!=input_kind for item in requirements):
        raise WorkflowError("upstream_input_kind_mismatch","Required stage input kinds differ.")
    source_execution_kinds={articles["report"]["execution_kind"]}
    source_execution_kinds.update(item["requirements"]["source_execution_kind"] for item in requirements)
    model_execution_kinds={item["requirements"]["model_execution_kind"] for item in requirements}
    for block in articles["report"]["blocks"]:
        lineage=block.get("translation_lineage")
        if isinstance(lineage,dict):
            producer=lineage.get("producer")
            if isinstance(producer,dict) and producer.get("execution_kind"):
                model_execution_kinds.add(producer["execution_kind"])
    sampling_execution_kinds={sampling["execution_kind"]}
    optional_execution_kinds=set()
    evidence_kinds={sampling["evidence_kind"]}
    evidence_kinds.update(item["requirements"]["evidence_kind"] for item in requirements)
    test_only=bool(articles["report"]["test_only"] or sampling["test_only"] or
        any(item["test_only"] for item in requirements))
    for report in optional_reports:
        if report.get("input_kind") != input_kind:
            raise WorkflowError("upstream_input_kind_mismatch", "Optional evidence has a different input_kind.")
        test_only = test_only or bool(report.get("test_only"))
        if report.get("evidence_kind"): evidence_kinds.add(report["evidence_kind"])
        optional_execution_kinds.add(report["execution_kind"])
        if report["_check_kind"]=="semantic":
            model_execution_kinds.add(report["execution_kind"])
    if articles["report"]["test_only"]: evidence_kinds.add("test_only")
    execution_kinds=source_execution_kinds|sampling_execution_kinds|optional_execution_kinds|model_execution_kinds
    if "controlled_test" in execution_kinds: test_only=True
    if test_only: evidence_kinds.add("test_only")
    else: evidence_kinds.add("actual")
    if input_kind=="user_provided" and test_only:
        raise WorkflowError("mixed_test_evidence","User-provided material cannot be mixed with test-only or controlled evidence.")
    execution_kind="controlled_test" if "controlled_test" in execution_kinds else "actual_local"
    source_id = {"input_identity":manifest["input_identity"], "source_sha256":manifest["source_sha256"],
                 "standard_id":manifest["standard_id"], "edition":manifest["edition"]}
    if not isinstance(quality_epoch,str) or not quality_epoch:
        raise WorkflowError("quality_epoch_invalid","A current ordinary-consumption quality epoch is required for bundle staging.")
    global_exceptions=[]
    for conflict in conflicts:
        global_exceptions.append(_exception("identity_conflict",details=conflict,
            item_ids=conflict["affected_item_ids"],requirement_ids=conflict["affected_requirement_ids"],
            status="conflict",evidence_hashes=list(conflict["content_hashes"])))
    for topic, rows in sorted(by_topic.items()):
        item_ids = sorted({item_id for row in rows for item_id in row["test_item_ids"]})
        requirement_ids = sorted(row["requirement_id"] for row in rows)
        stable_id = "PKG-" + _sha({"source_identity":source_id, "topic":topic, "item_ids":item_ids})[:24]
        related=[report for report in optional_reports if report.get("affected_package_ids") is None or
                 stable_id in report.get("affected_package_ids",[]) or topic in report.get("affected_package_ids",[])]
        semantic_reports=[report for report in related if report.get("_check_kind")=="semantic"]
        reference_reports=[report for report in related if report.get("_check_kind")=="reference"]
        items=[]
        for item_id in item_ids:
            item_rows=sorted((row for row in rows if item_id in row["test_item_ids"]),key=lambda row:row["requirement_id"])
            block_ids=sorted({span["block_id"] for row in item_rows for span in row["source_spans"]})
            source_evidence=[]
            for block_id in block_ids:
                source_block=block_map.get(block_id)
                if source_block is None:
                    raise WorkflowError("item_source_locator_missing","A test item references a source block without verified source metadata.")
                source_mode=typed_source_modes.get(block_id)
                if source_mode not in {"ready","pending_review"}:
                    raise WorkflowError("requirements_source_scope_missing","A source block has no typed requirements source_mode.")
                source_evidence.append({"block_id":block_id,"source_content_sha256":hashlib.sha256(
                    source_block["original_text"].encode("utf-8")).hexdigest(),
                    "source_metadata":source_block["source"],"source_mode":source_mode})
            item_requirement_ids=sorted(row["requirement_id"] for row in item_rows)
            item_requirement_content=[{key:value for key,value in row.items() if key!="task_id"} for row in item_rows]
            item_checks: list[dict[str, Any]]=[]
            for check_kind in ("semantic","reference"):
                check_reports=[report for report in related if report["_check_kind"]==check_kind]
                if not check_reports:
                    check:dict[str,Any]={"kind":check_kind,"status":"not_executed","results":[],"cards":[],"unresolved_block_ids":[]}
                    if check_kind=="semantic" and not semantic_reports_present:
                        basis=_source_only_semantic_basis(articles,articles_stage_manifest_path,
                            articles_stage_manifest_sha256,set(block_ids),source_blocks,typed_source_modes)
                        if basis is not None:
                            check["status"]="not_applicable_source_only"
                            check["applicability_basis"]=_item_source_only_semantic_basis(basis,articles,set(block_ids))
                    item_checks.append(check)
                    continue
                for check_report in check_reports:
                    item_block_set=set(block_ids)
                    scoped_cards=[]
                    for card in check_report.get("_cards",[]):
                        card_blocks=set(card.get("block_ids",[card.get("block_id")] if card.get("block_id") else []))
                        card_requirements=set(card.get("affected_requirement_ids",[]))
                        if (item_block_set.intersection(card_blocks) or set(item_requirement_ids).intersection(card_requirements)
                                or not card_blocks and not card_requirements):
                            scoped_cards.append(card)
                    unresolved=sorted(item_block_set.intersection(check_report.get("_unresolved_block_ids",[])))
                    check_results=[result for result in check_report.get("blocks",[]) if result.get("block_id") in item_block_set]
                    if check_kind=="reference":
                        check_results=[result for result in check_report.get("references",[]) if
                            set(result.get("affected_requirement_ids",[])).intersection(item_requirement_ids) or
                            not result.get("affected_requirement_ids")]
                    check_projection={"kind":check_kind,"status":check_report.get("status","pending_review"),
                        "execution_kind":check_report.get("execution_kind"),"evidence_kind":check_report.get("evidence_kind"),
                        "test_only":check_report.get("test_only"),"results":check_results,"cards":scoped_cards,
                        "unresolved_block_ids":unresolved}
                    item_checks.append(check_projection)
            row_hashes=[_sha({"requirement_id":row["requirement_id"],"content":row}) for row in item_requirement_content]
            related_hashes=[_sha(check) for check in item_checks]
            source_hashes=[source["source_content_sha256"] for source in source_evidence]
            scoped_hashes=sorted(set(row_hashes+source_hashes+related_hashes))
            content={"item_id":item_id,"test_item_ids":[item_id],"requirement_ids":item_requirement_ids,
                "requirements":item_requirement_content,"source_identity":source_id,"source_blocks":source_evidence,
                "related_checks":item_checks,"evidence_hashes":scoped_hashes}
            items.append({"item_id":item_id,"requirement_ids":content["requirement_ids"],"content":content,
                "content_sha256":_sha(content),"evidence_refs":[{"kind":"typed_item_evidence","sha256":digest}
                    for digest in scoped_hashes]})
        current_content = [{"requirement":row, "source_sha256":manifest["source_sha256"]} for row in sorted(rows,key=lambda r:r["requirement_id"])]
        version = "v-" + _sha({"items":current_content, "item_hashes":[item["content_sha256"] for item in items],
            "quality_epoch":quality_epoch,"evidence":sorted(evidence_hashes +
            [sampling["plan"]["population_sha256"], _sha(articles["report"])])})[:32]
        item_block_ids={row["block_id"] for row in rows}
        package_semantic_basis=None
        if not semantic_reports and not semantic_reports_present:
            package_semantic_basis=_source_only_semantic_basis(articles,articles_stage_manifest_path,
                articles_stage_manifest_sha256,item_block_ids,source_blocks,typed_source_modes)
        semantic_open=any(item_block_ids.intersection(report.get("_unresolved_block_ids",[])) or
            any(item_block_ids.intersection({card.get("block_id")} if card.get("block_id") else set())
                for card in report.get("_cards",[])) for report in semantic_reports)
        package_requirement_id_set={row["requirement_id"] for row in rows}
        reference_open=any(any(card.get("status") not in {"resolved","closed"} and
            (item_block_ids.intersection(card.get("block_ids",[])) or
             package_requirement_id_set.intersection(card.get("affected_requirement_ids",[])))
            for card in report.get("_cards",[])) for report in reference_reports)
        card_ids=[_sha({"kind":report["_check_kind"],"card":card})[:24] for report in related for card in report.get("_cards",[])
            if item_block_ids.intersection(card.get("block_ids",[card.get("block_id")] if card.get("block_id") else [])) or
               package_requirement_id_set.intersection(card.get("affected_requirement_ids",[]))]
        package_exceptions=[]
        for row in rows:
            row_items=sorted(row["test_item_ids"])
            row_evidence_hashes=[_sha({"requirement_id":row["requirement_id"],"content":row})]
            source_locators=[]
            for span in row["source_spans"]:
                source_block=block_map.get(span["block_id"])
                if source_block is not None:
                    source_digest=hashlib.sha256(source_block["original_text"].encode("utf-8")).hexdigest()
                    row_evidence_hashes.append(source_digest)
                    source_locators.append({**span,"source_metadata":source_block["source"],
                        "source_content_sha256":source_digest,"source_mode":typed_source_modes.get(span["block_id"])})
            review_details={"requirement":row,"source_locators":source_locators}
            if row["applicability"]=="unknown":
                package_exceptions.append(_exception("applicability_unknown",details={**review_details,
                    "required_review_category":"engineering_applicability_review"},
                    item_ids=row_items,requirement_ids=[row["requirement_id"]],status="open",evidence_hashes=row_evidence_hashes))
            if row["source_status"]!="ready_for_draft":
                category="source_pending_review" if row["source_status"]=="source_pending_review" else "source_scope_unresolved"
                package_exceptions.append(_exception(category,details={**review_details,
                    "required_review_category":"source_review"},item_ids=row_items,
                    requirement_ids=[row["requirement_id"]],status="open",evidence_hashes=row_evidence_hashes))
        for report_doc in related:
            kind=report_doc["_check_kind"]
            for card in report_doc.get("_cards",[]):
                card_block_ids=set(card.get("block_ids",[card.get("block_id")] if card.get("block_id") else []))
                card_requirement_ids=set(card.get("affected_requirement_ids",[]))
                covered_items=[item["item_id"] for item in items if
                    set(item["requirement_ids"]).intersection(card_requirement_ids) or
                    set(span["block_id"] for req in rows if req["requirement_id"] in item["requirement_ids"] for span in req["source_spans"]).intersection(card_block_ids)]
                unknown_scope=not card_block_ids and not card_requirement_ids
                if not covered_items and unknown_scope:
                    covered_items=item_ids
                if covered_items:
                    package_exceptions.append(_exception(f"{kind}_card",details={"card":card},item_ids=covered_items,
                        requirement_ids=sorted(package_requirement_id_set.intersection(card_requirement_ids)) or (requirement_ids if unknown_scope else []),
                        status="open",evidence_hashes=[_sha({"kind":kind,"card":card})]))
            unresolved_blocks=set(report_doc.get("_unresolved_block_ids",[]))
            if unresolved_blocks:
                unresolved_items=[item["item_id"] for item in items if
                    any(span["block_id"] in unresolved_blocks for req in rows if req["requirement_id"] in item["requirement_ids"]
                        for span in req["source_spans"])]
                if unresolved_items:
                    unresolved_requirements=sorted({row["requirement_id"] for row in rows if row["requirement_id"] in
                        {req_id for item in items if item["item_id"] in unresolved_items for req_id in item["requirement_ids"]}})
                else:
                    unresolved_items=item_ids
                    unresolved_requirements=requirement_ids
                package_exceptions.append(_exception("semantic_unresolved",details={"unresolved_block_ids":sorted(unresolved_blocks)},
                    item_ids=unresolved_items,requirement_ids=unresolved_requirements,status="open",
                    evidence_hashes=[_sha({"unresolved_block_ids":sorted(unresolved_blocks)})]))
        if not semantic_reports and package_semantic_basis is None:
            package_exceptions.append(_exception("semantic_not_executed",details={"check":"semantic"},
                item_ids=item_ids,requirement_ids=requirement_ids,status="not_executed",evidence_hashes=[]))
        if not reference_reports:
            package_exceptions.append(_exception("reference_not_executed",details={"check":"reference"},
                item_ids=item_ids,requirement_ids=requirement_ids,status="not_executed",evidence_hashes=[]))
        package_exceptions=sorted(package_exceptions,key=lambda item:item["exception_id"])
        global_exceptions.extend(package_exceptions)
        entry = {"stable_id":stable_id,"package_version":version,"topic":topic,"item_ids":item_ids,"requirement_ids":requirement_ids,
            "items":items,"exceptions":package_exceptions,"quality_epoch":quality_epoch,
            "source_identity":source_id,"review_status":"pending","status":"draft",
            "professional_review_status":"pending","machine_pass_is_professional_approval":False,
            "unresolved_requirements":[row["requirement_id"] for row in rows if row["applicability"] == "unknown" or row["source_status"] != "ready_for_draft"],
            "semantic_status":"not_applicable_source_only" if package_semantic_basis is not None else ("not_executed" if not semantic_reports else ("open" if semantic_open else "checked_pending_professional_review")),
            "reference_status":"not_executed" if not reference_reports else ("open" if reference_open else "checked_pending_professional_review"),
            "open_card_ids":card_ids,
            "input_kind":input_kind,"execution_kind":execution_kind,
            "source_execution_kind":sorted(source_execution_kinds),
            "sampling_execution_kind":sorted(sampling_execution_kinds),
            "optional_execution_kind":sorted(optional_execution_kinds),
            "model_execution_kind":sorted(model_execution_kinds),
            "evidence_kind":sorted(evidence_kinds)}
        if package_semantic_basis is not None:
            entry["semantic_applicability_basis"]=package_semantic_basis
        packages.append(entry)
        identity_entry:dict[str,Any]={"stable_id":stable_id,"topic":topic,"item_ids":item_ids,"requirement_ids":requirement_ids,
            "items":items,"exceptions":package_exceptions,"package_version":version,"quality_epoch":quality_epoch}
        if package_semantic_basis is not None:
            identity_entry["semantic_status"]="not_applicable_source_only"
            identity_entry["semantic_applicability_basis"]=package_semantic_basis
        identity_entries.append(identity_entry)
        note_path=f"staging/packages/{stable_id}/{version}.md"
        lines=[_frontmatter({"esa_doc_kind":"audit_package_draft","esa_job_id":manifest["job_id"],
            "esa_standard_id":manifest["standard_id"],"esa_edition":manifest["edition"],
            "esa_source_sha256":manifest["source_sha256"],"esa_package_id":stable_id,
            "esa_package_version":version,"esa_review_status":"pending","status":"draft",
            "tags":["esa/audit-package","esa/draft"]}), f"# {topic}", "",
            "> Draft for professional review. Machine checks do not constitute professional sign-off.", ""]
        for row in sorted(rows,key=lambda r:r["requirement_id"]):
            source_ref=row["source_spans"][0]
            source_block=block_map.get(source_ref["block_id"],{})
            page=source_block.get("source",{}).get("pdf_page")
            lines.extend([f"## {row['requirement_id']}", "", row["summary"], "",
                f"Applicability: `{row['applicability']}` · Risk: `{row['risk_tier']}` · Source status: `{row['source_status']}`", "",
                f"Source: [page {page}](../../source-index.md#page-{page}) · `{source_ref['block_id']}:{source_ref['start']}-{source_ref['end']}`", "",
                "Source spans:", ""])
            for span in row["source_spans"]:
                lines.append(f"- `{span['block_id']}:{span['start']}-{span['end']}` — {span['quote']}")
                source_page=block_map.get(span["block_id"],{}).get("source",{}).get("pdf_page")
                if source_page in page_images:
                    lines.extend(["",f"![[../../{page_images[source_page]}]]"])
            lines.append("")
            for field in row["fields"]:
                lines.append(f"- **{field['name']}**: {field.get('value','(待补)')}")
        files[note_path]="\n".join(lines).encode("utf-8")
    files["staging/index.md"] = ("# Audit packages\n\n" + "\n".join(
        f"- [[packages/{item['stable_id']}/{item['package_version']}.md|{item['topic']}]] — `{item['stable_id']}` / `{item['package_version']}` · draft / pending"
        for item in packages) + "\n").encode("utf-8")
    base={"filters":{"and":["file.inFolder(\"staging/packages\")",'file.ext == "md"',
            'esa_doc_kind == "audit_package_draft"',f'esa_job_id == "{manifest["job_id"]}"',
            f'esa_standard_id == "{manifest["standard_id"]}"']},
        "views":[{"name":"审核包总览","type":"table","order":["file.name","esa_package_id","esa_package_version","esa_review_status","esa_standard_id","esa_edition"]},
                 {"name":"待复核","type":"table","filters":{"and":['esa_review_status == "pending"']},"order":["file.name","esa_package_id","esa_package_version"]}]}
    files["staging/packages.base"]=(json.dumps(base,ensure_ascii=False,indent=2)+"\n").encode("utf-8")
    sampling_material=sampling["output_paths"]["review-material.md"].read_bytes()
    files["staging/sampling-review.md"]=sampling_material
    staged_cards=[]
    for report_doc in optional_reports:
        kind=report_doc["_check_kind"]
        for card in report_doc.get("_cards",[]):
            card_id=_sha({"kind":kind,"card":card})[:24]
            card_path=f"staging/cards/{kind}/{card_id}.md"
            card_title=str(card.get("title") or card.get("category") or f"{kind} review card")
            files[card_path]=(f"# {card_title}\n\n> Open review evidence; this card does not grant professional approval.\n\n```json\n"
                +json.dumps(card,ensure_ascii=False,sort_keys=True,indent=2)+"\n```\n").encode("utf-8")
            staged_cards.append({"card_id":card_id,"kind":kind,"path":card_path,"sha256":hashlib.sha256(files[card_path]).hexdigest()})
    conflict_lines=["# Open issues and conflict queue", ""]
    for package in packages:
        for req_id in package["unresolved_requirements"]:
            conflict_lines.append(f"- `{package['stable_id']}` `{req_id}`: applicability or source scope remains unresolved; professional review required.")
        if package["semantic_status"]=="open":
            conflict_lines.append(f"- `{package['stable_id']}`: semantic review has unresolved items; professional review required.")
        if package["reference_status"]=="open":
            conflict_lines.append(f"- `{package['stable_id']}`: source references remain unresolved; professional review required.")
    for conflict in conflicts:
        conflict_lines.append(f"- Identity conflict `{conflict['identity']}`: `{conflict['reason']}`; competing content hashes are `{', '.join(conflict['content_hashes'])}`. No note was created.")
    for report_doc in optional_reports:
        for card in report_doc.get("_cards",[]):
            conflict_lines.append(f"- Optional semantic review card: `{card.get('card_id','unidentified')}` — remains open until resolved.")
    if len(conflict_lines)>2:
        files["staging/conflicts.md"]=("\n".join(conflict_lines)+"\n").encode("utf-8")
    report={"schema_version":"1.0", "job_id":manifest["job_id"], **source_id, "status":"draft_pending_review", "input_kind":input_kind,
        "quality_epoch":quality_epoch,"exceptions":sorted(global_exceptions,key=lambda item:item["exception_id"]),
        "execution_kind":execution_kind,"test_only":test_only,"packages":packages,
        "attachments":attachments,
        "cards":staged_cards,"sampling_material":{"path":"staging/sampling-review.md","sha256":hashlib.sha256(sampling_material).hexdigest()},
        "provenance":{"source_execution_kind":sorted(source_execution_kinds),
            "sampling_execution_kind":sorted(sampling_execution_kinds),
            "optional_execution_kind":sorted(optional_execution_kinds),
            "model_execution_kind":sorted(model_execution_kinds),"evidence_kind":sorted(evidence_kinds)},
        "optional_checks":{"semantic":("not_applicable_source_only" if packages and all(p["semantic_status"]=="not_applicable_source_only" for p in packages)
                            else "not_executed") if not any(r.get("_check_kind")=="semantic" for r in optional_reports) else "pending_review",
                            "reference":"not_executed" if not any(r.get("_check_kind")=="reference" for r in optional_reports) else "pending_review"},"professional_approval":False,
        "notes_created":len(packages),"unresolved_count":sum(len(p["unresolved_requirements"]) for p in packages)}
    identity_map={"schema_version":"1.0","source_identity":source_id,"packages":identity_entries,
        "exceptions":sorted(global_exceptions,key=lambda item:item["exception_id"]),"quality_epoch":quality_epoch,
        "conflicts":conflicts,"input_kind":input_kind,"execution_kind":execution_kind,"test_only":test_only}
    try: validate_workflow_document(report,"audit_bundle_manifest")
    except WorkflowError as error:
        cause=error.__cause__
        path="_".join(str(item) for item in getattr(cause,"path",[]))
        raise WorkflowError("bundle_manifest_schema_invalid"+("_"+path if path else ""),"Generated bundle manifest violates its schema.") from error
    try: validate_workflow_document(identity_map,"audit_bundle_identity_map")
    except WorkflowError as error: raise WorkflowError("identity_map_schema_invalid","Generated identity map violates its schema.") from error
    return report,identity_map,files


def _page_image_attachments(job: dict[str,Any], article_stage: dict[str,Any], requirements: list[dict[str,Any]],
                            source_blocks:dict[str,dict[str,Any]]|None=None) -> tuple[dict[int,str],list[dict[str,str]],dict[str,bytes]]:
    roles={item["role"]:item["path"] for item in article_stage["manifest"]["inputs"]}
    candidate_path=resolve_local_path(roles["candidate_stage_manifest"],require_exists=True)
    from source_contract import validate_stage
    candidate_stage=validate_stage(candidate_path)
    candidate=load_json(candidate_stage["output_paths"]["candidates.json"])
    blocks={row["block_id"]:row for row in candidate.get("blocks",[]) if isinstance(row,dict)}
    blocks.update(source_blocks or {})
    needed={blocks[span["block_id"]]["source"]["pdf_page"] for loaded in requirements
        for row in loaded["requirements"]["requirements"] for span in row["source_spans"]
        if span["block_id"] in blocks and blocks[span["block_id"]].get("source",{}).get("pdf_page")}
    stage_root=Path(candidate_path).parent.resolve(strict=True)
    page_images:dict[int,str]={}; attachments:list[dict[str,str]]=[]; files:dict[str,bytes]={}
    for page in candidate.get("pages",[]):
        page_no=page.get("pdf_page")
        image_rel=page.get("image_path")
        if page_no not in needed or not image_rel: continue
        relative=Path(image_rel)
        if relative.is_absolute() or ".." in relative.parts:
            raise WorkflowError("unsafe_attachment_path","Page-image paths must be relative to the bound candidate stage.")
        image=resolve_local_path(str(stage_root/relative),require_exists=True)
        source_parts=[stage_root.joinpath(*relative.parts[:index]) for index in range(1,len(relative.parts)+1)]
        if any(is_link_or_reparse(part) for part in source_parts) or is_link_or_reparse(image) or not is_within(image,stage_root) or not image.is_file():
            raise WorkflowError("unsafe_attachment_path","A page image escaped the candidate stage or uses a reparse path.")
        digest=hash_file(image)
        if digest!=page.get("image_sha256"):
            raise WorkflowError("attachment_hash_mismatch","A source page image differs from its declared hash.")
        suffix=image.suffix.lower()
        if suffix not in {".png",".jpg",".jpeg",".webp"}:
            raise WorkflowError("attachment_type_unsupported","Only recognized raster source images can be staged.")
        output=f"staging/attachments/page-{int(page_no):04d}{suffix}"
        page_images[int(page_no)]=f"attachments/page-{int(page_no):04d}{suffix}"
        attachments.append({"path":output,"sha256":digest,"source_path":str(image)})
        files[output]=image.read_bytes()
    return page_images,attachments,files


def render(request_path: Path) -> int:
    request=load_workflow_request(request_path,"audit_bundle_request")
    manifest_path=resolve_local_path(request["manifest_path"],require_exists=True)
    job=validate_workflow_job(manifest_path)
    try:
        from quality_control import assert_quality_consumable as quality_gate, resolve_quality_control as quality_resolver
    except ImportError:
        raise WorkflowError("control_chain_unsupported","The quality-control consumer API is required to bind an audit bundle to the current epoch.")
    try:
        quality_epoch=quality_gate(manifest_path,stage_kind="staging")
    except WorkflowError as gate_error:
        if gate_error.code!="quality_paused": raise
        control=quality_resolver(manifest_path,stage_kind="staging",purpose="diagnostic_recheck")
        diagnostic={"schema_version":"1.0","job_id":job["manifest"]["job_id"],
            "input_identity":job["manifest"]["input_identity"],"stage_id":request["stage_id"],
            "status":"blocked","code":"quality_paused","quality_epoch":control.get("quality_epoch"),
            "pause_events":[{"event_id":event.get("event_id"),"stage_kind":event.get("stage_kind"),
                "severity":event.get("severity")} for event in control.get("pause_events",[])],
            "rendered_body_files":[],"professional_approval":False}
        validate_workflow_document(diagnostic,"audit_bundle_diagnostic_report")
        outputs={"diagnostic-report.json":canonical_json(diagnostic)}
        inputs=[{"role":"job_manifest","path":str(manifest_path),"sha256":hash_file(manifest_path)}]
        record=build_workflow_stage_record(job=job,stage_id=request["stage_id"],stage_type="audit_bundle_blocked",
            request=request,inputs=inputs,outputs=[{"path":name,"sha256":hashlib.sha256(data).hexdigest()} for name,data in outputs.items()])
        created=commit_workflow_stage(stage_dir=resolve_workflow_stage_directory(job,request["stage_id"]),record=record,output_bytes=outputs)
        return _say("blocked","quality_paused",["diagnostic-report.json","stage-manifest.json"],"Resolve the quality pause and use a new stage_id after permitted recovery.")
    if isinstance(quality_epoch,bool) or not isinstance(quality_epoch,str) or not quality_epoch:
        raise WorkflowError("control_chain_invalid","The quality-control API returned an invalid epoch.")
    articles_path=resolve_local_path(request["articles_stage_manifest_path"],require_exists=True)
    sampling_path=resolve_local_path(request["sampling_stage_manifest_path"],require_exists=True)
    articles=load_articles_stage(articles_path,allow_controlled_test=request["allow_controlled_test"])
    sampling=load_sampling_stage(sampling_path,allow_controlled_test=request["allow_controlled_test"])
    req_paths=[resolve_local_path(item,require_exists=True) for item in request["requirements_stage_manifest_paths"]]
    requirements=[load_requirements_stage(path,allow_controlled_test=request["allow_controlled_test"]) for path in req_paths]
    identity=job["manifest"]
    _identity(articles["report"],identity)
    _identity(sampling["source_identity"],identity)
    for loaded in requirements: _identity(loaded["requirements"],identity)
    if articles["report"]["input_kind"] != sampling["input_kind"] or any(x["requirements"]["input_kind"] != articles["report"]["input_kind"] for x in requirements):
        raise WorkflowError("upstream_input_kind_mismatch","Required stages have different input_kind values.")
    # Core typed consumers recompute current source, requirements and sampling evidence.
    optional_reports=[]
    if request.get("semantic_stage_manifest_paths"):
        from semantic_review import load_semantic_stage
        for raw in request["semantic_stage_manifest_paths"]:
            sem=load_semantic_stage(resolve_local_path(raw,require_exists=True),allow_controlled_test=request["allow_controlled_test"])
            _identity(sem["report"],identity); optional_reports.append({**sem["report"],"_check_kind":"semantic","_cards":sem["cards"],"_unresolved_block_ids":sem["unresolved_block_ids"]})
    if request.get("reference_stage_manifest_paths"):
        from reference_check import load_reference_stage
        for raw in request["reference_stage_manifest_paths"]:
            ref=load_reference_stage(resolve_local_path(raw,require_exists=True),allow_controlled_test=request["allow_controlled_test"])
            _identity(ref["reference_report"],identity); optional_reports.append({**ref["reference_report"],"_check_kind":"reference","_cards":ref["open_cards"]})
    article_stage=validate_workflow_stage(articles_path,expected_stage_type="draft_articles",allow_controlled_test=request["allow_controlled_test"])
    sampling_stage=sampling["stage"]
    requirement_stages=[loaded["stage"] for loaded in requirements]
    source_blocks=_requirements_source_blocks(requirements,identity,allow_controlled_test=request["allow_controlled_test"])
    evidence_hashes=[article_stage["manifest"]["manifest_sha256"],sampling_stage["manifest"]["manifest_sha256"],
        *[stage["manifest"]["manifest_sha256"] for stage in requirement_stages]]
    optional_stage_paths=[resolve_local_path(path,require_exists=True) for path in
        [*request.get("semantic_stage_manifest_paths",[]),*request.get("reference_stage_manifest_paths",[])]]
    evidence_hashes.extend(hash_file(path) for path in optional_stage_paths)
    page_images,attachments,image_bytes=_page_image_attachments(job,article_stage,requirements,source_blocks)
    report,identity_map,output_bytes=_make_packages(job,articles,requirements,sampling,optional_reports,evidence_hashes,
        page_images,attachments,source_blocks,quality_epoch,articles_path,article_stage["manifest"]["manifest_sha256"])
    output_bytes.update(image_bytes)
    if report["test_only"] and (report["input_kind"]!="synthetic" or not request["allow_controlled_test"]):
        raise WorkflowError("controlled_test_forbidden","Only explicitly authorized synthetic test evidence may be used.")
    output_bytes["bundle-request.json"]=canonical_json(request)
    output_bytes["bundle-manifest.json"]=canonical_json(report)
    output_bytes["identity-map.json"]=canonical_json(identity_map)
    inputs=[]
    for role,path in [("job_manifest",manifest_path),("articles_stage_manifest",articles_path),("sampling_stage_manifest",sampling_path),*[(f"requirements_stage_manifest_{i:04d}",p) for i,p in enumerate(req_paths)]]:
        inputs.append({"role":role,"path":str(path),"sha256":hash_file(path)})
    for i,raw in enumerate(request.get("semantic_stage_manifest_paths",[])):
        path=resolve_local_path(raw,require_exists=True); inputs.append({"role":f"semantic_stage_manifest_{i:04d}","path":str(path),"sha256":hash_file(path)})
    for i,raw in enumerate(request.get("reference_stage_manifest_paths",[])):
        path=resolve_local_path(raw,require_exists=True); inputs.append({"role":f"reference_stage_manifest_{i:04d}","path":str(path),"sha256":hash_file(path)})
    output_records=[{"path":name,"sha256":hashlib.sha256(data).hexdigest()} for name,data in sorted(output_bytes.items())]
    stage_dir=resolve_workflow_stage_directory(job,request["stage_id"])
    record=build_workflow_stage_record(job=job,stage_id=request["stage_id"],stage_type="audit_bundle",request=request,inputs=inputs,outputs=output_records)
    created=commit_workflow_stage(stage_dir=stage_dir,record=record,output_bytes=output_bytes)
    return _say("complete","built" if created else "idempotent",[*output_bytes,"stage-manifest.json"])


def load_bundle_stage(stage_manifest_path: Path, *, allow_controlled_test: bool = False) -> dict[str, Any]:
    """Revalidate every bound source stage and recompute all staged note bytes."""
    stage_path=resolve_local_path(str(stage_manifest_path),require_exists=True)
    if load_json(stage_path).get("stage_type") == "received_audit_bundle":
        from received_bundle import load_received_bundle
        return load_received_bundle(stage_path, allow_controlled_test=allow_controlled_test)
    manifest_path=resolve_local_path(str(stage_path.parent.parent.parent/"manifest.json"),require_exists=True)
    try:
        from quality_control import assert_quality_consumable as quality_gate
    except ImportError:
        raise WorkflowError("control_chain_unsupported","The quality-control consumer API is required to revalidate the saved bundle epoch.")
    else:
        current_quality_epoch=quality_gate(manifest_path,stage_kind="staging")
    stage=validate_workflow_stage(stage_path,expected_stage_type="audit_bundle",allow_controlled_test=allow_controlled_test)
    paths=stage["output_paths"]
    stored_report=load_json(paths["bundle-manifest.json"])
    if stored_report.get("quality_epoch")!=current_quality_epoch:
        raise WorkflowError("bundle_quality_epoch_mismatch","The bundle was produced under a different quality-control epoch.")
    request=load_workflow_request(paths["bundle-request.json"],"audit_bundle_request")
    if hashlib.sha256(canonical_json(request)).hexdigest()!=stage["manifest"]["request_sha256"]:
        raise WorkflowError("bundle_request_mismatch","Saved bundle request differs from its committed request hash.")
    requested_manifest=resolve_local_path(request["manifest_path"],require_exists=True)
    job=stage["job"]
    if (requested_manifest!=job["manifest_path"] or request["stage_id"]!=stage["manifest"]["stage_id"] or
        any(stage["manifest"].get(key)!=job["manifest"].get(key) for key in
            ("job_id","input_identity","standard_id","edition","source_sha256"))):
        raise WorkflowError("bundle_request_job_mismatch","Saved request does not bind the exact registered job and stage identity.")
    manifest_path=job["manifest_path"]
    expected_inputs={"job_manifest":manifest_path,
        "articles_stage_manifest":resolve_local_path(request["articles_stage_manifest_path"],require_exists=True),
        "sampling_stage_manifest":resolve_local_path(request["sampling_stage_manifest_path"],require_exists=True)}
    expected_inputs.update({f"requirements_stage_manifest_{i:04d}":resolve_local_path(raw,require_exists=True)
        for i,raw in enumerate(request["requirements_stage_manifest_paths"])})
    expected_inputs.update({f"semantic_stage_manifest_{i:04d}":resolve_local_path(raw,require_exists=True)
        for i,raw in enumerate(request.get("semantic_stage_manifest_paths",[]))})
    expected_inputs.update({f"reference_stage_manifest_{i:04d}":resolve_local_path(raw,require_exists=True)
        for i,raw in enumerate(request.get("reference_stage_manifest_paths",[]))})
    actual_inputs={item["role"]:resolve_local_path(item["path"],require_exists=True) for item in stage["manifest"]["inputs"]}
    if actual_inputs!=expected_inputs:
        raise WorkflowError("bundle_request_inputs_mismatch","Saved request paths do not exactly match the committed stage input roles and paths.")
    req=expected_inputs["articles_stage_manifest"]
    articles=load_articles_stage(req,allow_controlled_test=allow_controlled_test)
    sampling=load_sampling_stage(resolve_local_path(request["sampling_stage_manifest_path"],require_exists=True),allow_controlled_test=allow_controlled_test)
    requirements=[load_requirements_stage(resolve_local_path(raw,require_exists=True),allow_controlled_test=allow_controlled_test)
                  for raw in request["requirements_stage_manifest_paths"]]
    _identity(articles["report"],job["manifest"])
    _identity(sampling["source_identity"],job["manifest"])
    for loaded in requirements: _identity(loaded["requirements"],job["manifest"])
    optional=[]
    for raw in request.get("semantic_stage_manifest_paths",[]):
        from semantic_review import load_semantic_stage
        result=load_semantic_stage(resolve_local_path(raw,require_exists=True),allow_controlled_test=allow_controlled_test)
        optional.append({**result["report"],"_check_kind":"semantic","_cards":result["cards"],"_unresolved_block_ids":result["unresolved_block_ids"]})
    for raw in request.get("reference_stage_manifest_paths",[]):
        from reference_check import load_reference_stage
        result=load_reference_stage(resolve_local_path(raw,require_exists=True),allow_controlled_test=allow_controlled_test)
        optional.append({**result["reference_report"],"_check_kind":"reference","_cards":result["open_cards"]})
    for report in optional:
        if report.get("input_kind") != articles["report"]["input_kind"]:
            raise WorkflowError("upstream_input_kind_mismatch","Optional evidence no longer shares the committed input kind.")
        _identity(report,job["manifest"])
    if any(item["requirements"]["input_kind"]!=articles["report"]["input_kind"] for item in requirements) or sampling["input_kind"]!=articles["report"]["input_kind"]:
        raise WorkflowError("upstream_input_kind_mismatch","Bundle dependencies no longer share the committed input kind.")
    article_meta=validate_workflow_stage(req,expected_stage_type="draft_articles",allow_controlled_test=allow_controlled_test)
    sample_meta=sampling["stage"]
    requirement_meta=[item["stage"] for item in requirements]
    source_blocks=_requirements_source_blocks(requirements,job["manifest"],allow_controlled_test=allow_controlled_test)
    evidence=[article_meta["manifest"]["manifest_sha256"],sample_meta["manifest"]["manifest_sha256"],
        *[item["manifest"]["manifest_sha256"] for item in requirement_meta]]
    evidence.extend(hash_file(resolve_local_path(raw,require_exists=True)) for raw in
        [*request.get("semantic_stage_manifest_paths",[]),*request.get("reference_stage_manifest_paths",[])])
    page_images,attachments,image_bytes=_page_image_attachments(job,article_meta,requirements,source_blocks)
    report,identity,expected=_make_packages(job,articles,requirements,sampling,optional,evidence,page_images,attachments,
        source_blocks,current_quality_epoch,req,article_meta["manifest"]["manifest_sha256"])
    expected.update(image_bytes)
    expected["bundle-request.json"]=canonical_json(request)
    expected["bundle-manifest.json"]=canonical_json(report)
    expected["identity-map.json"]=canonical_json(identity)
    if set(expected)!=set(paths) or any(paths[name].read_bytes()!=data for name,data in expected.items()):
        raise WorkflowError("bundle_recomputation_mismatch","Bundle manifest, identity map, note, Bases or link output differs from current dependency recomputation.")
    if report["test_only"] and (report["input_kind"]!="synthetic" or not allow_controlled_test):
        raise WorkflowError("controlled_test_forbidden","A consumer must independently authorize synthetic test-only bundles.")
    return {"stage":stage,"bundle":report,"identity_map":identity,"files":paths,"packages":report["packages"],
        "exceptions":report["exceptions"],"quality_epoch":current_quality_epoch,
        "input_kind":report["input_kind"],"execution_kind":report["execution_kind"],
        "test_only":report["test_only"],"provenance":report["provenance"]}


def main(argv: list[str] | None = None) -> int:
    configure_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    render_cmd = sub.add_parser("render")
    render_cmd.add_argument("--request", required=True, type=Path)
    received_cmd = sub.add_parser("render-received", help="Stage a previously received, frozen delivery for review")
    received_cmd.add_argument("--request", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        request=resolve_local_path(str(args.request if args.request.is_absolute() else Path.cwd()/args.request),require_exists=True)
        if args.command == "render-received":
            received = load_workflow_request(request, "received_bundle_request")
            from received_bundle import render_received_bundle
            created, files = render_received_bundle(received)
            return _say("complete", "rendered" if created else "idempotent", files)
        return render(request)
    except WorkflowError as error:
        if error.code in {"control_chain_invalid","control_chain_unsupported","controlled_test_forbidden","quality_paused"}:
            return _say("blocked",error.code,message="Resolve quality control or evidence blockers before staging.")
        return _say("conflict" if "conflict" in error.code or "mismatch" in error.code or "duplicate" in error.code else "rejected",error.code)
    except ContractError as error:
        return _say("rejected",error.code)
    except (OSError,ValueError,KeyError,TypeError):
        return _say("rejected","filesystem_or_manifest_error")


if __name__ == "__main__":
    raise SystemExit(main())
