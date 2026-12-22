"""Import scoped transcription confirmations as a new, unreviewed source candidate."""
from __future__ import annotations

import argparse
from contextvars import ContextVar
from copy import deepcopy
import json
from pathlib import Path
from typing import Any, NoReturn

from job_contract import (ContractError, canonical_json, hash_file, load_json, resolve_local_path,
                          sha256_bytes, validate_job_manifest)
from json_io import configure_utf8_output
from source_contract import (artifact_inputs, request_sha256, resolve_stage_directory, stage_manifest_sha256,
                             validate_stage, verify_stage_inputs, write_new_file)
from workflow_contract import load_workflow_request, validate_workflow_document

_RELOADING: ContextVar[tuple[str, ...]] = ContextVar('source_revision_reloading', default=())
_CONFIRMED_FLAGS = ('source_character_error_confirmed', 'source_unit_transcription_error_confirmed',
                    'source_partial_omission_confirmed', 'source_coverage_omission_confirmed')


def _fail(code: str, message: str) -> NoReturn:
    raise ContractError(code, message)


def _reference(role: str, path: Path) -> dict[str, str]:
    safe = resolve_local_path(str(path), require_exists=True)
    return {'role': role, 'path': str(safe), 'sha256': hash_file(safe)}


def _check_cell_page_box(page_bbox: list[float], image_path: Path) -> None:
    with image_path.open('rb') as image:
        header = image.read(24)
    if len(header) != 24 or header[:16] != b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR':
        _fail('revision_cell_scope', 'Split-cell geometry requires a PNG source page.')
    width = int.from_bytes(header[16:20], 'big')
    height = int.from_bytes(header[20:24], 'big')
    left, top, right, bottom = page_bbox
    if not (0 <= left < right <= width and 0 <= top < bottom <= height):
        _fail('revision_cell_scope', 'Each split-cell bounding box must lie inside the confirmed page image.')


def _validate_cell_splits(corrections: list[dict[str, Any]], blocks: dict[str, dict[str, Any]]) -> None:
    """Allow repeated old blocks only as a complete, ordered split of one table row."""
    groups: dict[str, list[dict[str, Any]]] = {}
    other_blocks: set[str] = set()
    for correction in corrections:
        old_ids = [old['block_id'] for old in correction['original_blocks']]
        if 'table_cell_slice' in correction:
            groups.setdefault(old_ids[0], []).append(correction)
        else:
            other_blocks.update(old_ids)
    if other_blocks.intersection(groups):
        _fail('revision_overlap', 'A split source block cannot also be used by a separate correction.')
    for block_id, group in groups.items():
        original = blocks.get(block_id)
        if original is None:
            _fail('revision_scope_mismatch', 'A split source block must be present in the base candidate.')
        first = group[0]
        row = first['table_cell']
        end = 0
        right = 0.0
        min_bottom = float('inf')
        max_top = 0.0
        for correction in group:
            location = correction['table_cell']
            segment = correction['table_cell_slice']
            left, top, end_x, bottom = segment['page_bbox']
            if (any(correction[key] != first[key] for key in ('clause_id', 'pdf_page', 'confirmation'))
                    or (location['table_id'], location['row_key']) != (row['table_id'], row['row_key'])):
                _fail('revision_cell_scope', 'A split must bind one table row, page and confirmation.')
            if segment['start'] != end or segment['end'] <= end or not (left >= right):
                _fail('revision_cell_scope', 'Split cells must partition the original text in left-to-right page order.')
            end = segment['end']
            right = end_x
            max_top = max(max_top, top)
            min_bottom = min(min_bottom, bottom)
        if len(group) < 2 or end != len(original['original_text']) or not max_top < min_bottom:
            _fail('revision_cell_scope', 'A split needs at least two cells covering the entire original block on one row.')


def _confirmation(correction: dict[str, Any], packet: dict[str, Any], base: dict[str, Any],
                  base_path: Path, outputs: dict[str, Path]) -> list[dict[str, str]]:
    refs = correction['confirmation']
    inputs = []
    documents = {}
    for kind in ('question', 'response'):
        path = resolve_local_path(refs[kind + '_path'], require_exists=True)
        if hash_file(path) != refs[kind + '_sha256']:
            _fail('revision_confirmation_changed', 'A confirmation file no longer matches its declared hash.')
        documents[kind] = load_json(path)
        inputs.append(_reference(correction['correction_id'] + ':' + kind, path))
    question, response = documents['question'], documents['response']
    if (response.get('question_id') != question.get('question_id')
            or response.get('question_sha256') != refs['question_sha256']
            or not isinstance(response.get('reviewer_id'), str) or not response['reviewer_id'].strip()):
        _fail('revision_confirmation_invalid', 'The response must bind this question and identify its actual reviewer.')
    options = [o for o in question.get('options', []) if o.get('choice') == response.get('actual_user_reply')]
    if len(options) != 1 or not isinstance(options[0].get('proposed_decision'), dict):
        _fail('revision_confirmation_invalid', 'The recorded answer must select one concrete confirmation decision.')
    decision = options[0]['proposed_decision']
    if response.get('accepted_decision') != decision or not any(decision.get(flag) is True for flag in _CONFIRMED_FLAGS):
        _fail('revision_confirmation_invalid', 'Uncertain, absent or unrelated decisions cannot authorize source corrections.')
    if correction['operation'] == 'insert' and decision.get('source_coverage_omission_confirmed') is not True:
        _fail('revision_confirmation_scope', 'Inserting absent text requires an explicit source omission confirmation.')
    if packet['test_only']:
        if response.get('test_only') is not True or response.get('human_confirmed') is not False:
            _fail('revision_confirmation_invalid', 'Synthetic confirmations must be explicit test-only, not real human records.')
    elif (response.get('human_confirmed') is not True or response.get('test_only', False) is not False
          or not isinstance(response.get('recorded_at_utc'), str) or not response['recorded_at_utc'].strip()):
        _fail('revision_confirmation_invalid', 'Actual corrections require a recorded, non-test human confirmation.')
    if (question.get('source_sha256') != packet['source_sha256']
            or question.get('pdf_page') != correction['pdf_page']
            or any(question.get(k) != base.get(k) for k in ('standard_id', 'edition'))):
        _fail('revision_confirmation_scope', 'The confirmation belongs to a different source, edition or physical page.')
    evidence = None
    if question.get('coverage_evidence_path'):
        path = resolve_local_path(question['coverage_evidence_path'], require_exists=True)
        if hash_file(path) != question.get('coverage_evidence_sha256'):
            _fail('revision_confirmation_changed', 'The question coverage evidence changed.')
        evidence = load_json(path)
        inputs.append(_reference(correction['correction_id'] + ':coverage_evidence', path))
        bound_base = evidence.get('stage_manifest_sha256')
        if evidence.get('candidate_sha256') != hash_file(outputs['candidates.json']):
            _fail('revision_confirmation_scope', 'The confirmation must bind the exact base candidate, not a reused block ID.')
    else:
        bound_base = question.get('base_stage_manifest_sha256')
    if bound_base != hash_file(base_path):
        _fail('revision_confirmation_scope', 'The confirmation must bind this exact base source stage.')
    clause = correction['clause_id']
    table_cell = correction.get('table_cell')
    table_cell_slice = correction.get('table_cell_slice')
    if table_cell is not None:
        if correction['operation'] != 'replace' or len(correction['original_blocks']) != 1:
            _fail('revision_cell_scope', 'A table-cell correction must replace exactly one original source block.')
        block = correction['original_blocks'][0]['block_id']
        before = next((b['original_text'] for b in base['blocks'] if b['block_id'] == block), None)
        entries = question.get('table_cell_confirmations', [])
        expected = {'correction_id': correction['correction_id'], 'clause_id': clause, 'table_cell': table_cell,
                    'block_id': block, 'raw_text': before, 'transcription': correction['replacement_text']}
        if table_cell_slice is not None:
            assert isinstance(before, str)
            expected.update(table_cell_slice=table_cell_slice,
                            raw_text=before[table_cell_slice['start']:table_cell_slice['end']])
        if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
            _fail('revision_confirmation_invalid', 'Table-cell confirmation entries must be a list of objects.')
        question_cell_ids = [item.get('correction_id') for item in entries]
        accepted = decision.get('accepted_cell_correction_ids')
        matches = [item for item in entries if item.get('correction_id') == correction['correction_id']]
        packet_cell_ids = {item['correction_id'] for item in packet['corrections']
                           if item.get('table_cell') is not None and item['confirmation'] == refs}
        if (question.get('clause_id') != clause or matches != [expected]
                or any(not isinstance(cid, str) for cid in question_cell_ids)
                or len(set(question_cell_ids)) != len(question_cell_ids)
                or not isinstance(accepted, list) or any(not isinstance(cid, str) for cid in accepted)
                or len(set(accepted)) != len(accepted)
                or set(accepted) != packet_cell_ids or set(question_cell_ids) != packet_cell_ids
                or correction['correction_id'] not in accepted):
            _fail('revision_confirmation_scope', 'The confirmation must bind and explicitly accept this exact table cell correction.')
        confirmed_text = expected['transcription']
    elif question.get('clause_id') == clause:
        confirmed_text = question.get('image_transcription_draft')
    elif clause in question.get('clauses', []) and evidence:
        drafts = [d for d in evidence.get('missing_clause_transcription_drafts', []) if d.get('clause_id') == clause]
        confirmed_text = drafts[0].get('transcription_draft') if len(drafts) == 1 else None
    else:
        confirmed_text = None
    if not isinstance(confirmed_text, str) or not confirmed_text.strip():
        _fail('revision_confirmation_scope', 'No exact clause transcription is present in this confirmation.')
    if table_cell is None and not confirmed_text.startswith(clause):
        confirmed_text = clause + ' ' + confirmed_text
    if confirmed_text != correction['replacement_text']:
        _fail('revision_confirmation_scope', 'Correction text differs from the actual confirmed transcription.')
    if correction['operation'] == 'insert':
        if evidence and clause in question.get('clauses', []):
            confirmed_gap = (evidence.get('candidate_neighbor_before', {}).get('block_id'),
                             evidence.get('candidate_neighbor_after', {}).get('block_id'),
                             question['clauses'].index(clause) + 1)
        else:
            confirmed_gap = (question.get('before_block_id'), question.get('after_block_id'),
                             question.get('insert_order'))
        requested_gap = (correction['before_block_id'], correction['after_block_id'], correction['insert_order'])
        if requested_gap != confirmed_gap:
            _fail('revision_confirmation_scope', 'Insertion location and order differ from the confirmed source gap.')
    if correction['operation'] == 'replace':
        if table_cell is None and question.get('block_id') is not None and [b['block_id'] for b in correction['original_blocks']] != [question['block_id']]:
            _fail('revision_confirmation_scope', 'Replacement blocks differ from the explicitly confirmed source block.')
        old = {b['block_id']: b for b in base['blocks']}
        before = '\n'.join(old[b['block_id']]['original_text'] for b in correction['original_blocks'])
        confirmed_before = question.get('raw_text', question.get('raw_retained_text'))
        if table_cell is None and confirmed_before != before:
            _fail('revision_confirmation_scope', 'The replacement would consume source text outside the confirmed original scope.')
    image_path = resolve_local_path(question.get('image_path', ''), require_exists=True)
    if hash_file(image_path) != question.get('image_sha256'):
        _fail('revision_confirmation_changed', 'The confirmation page image changed.')
    page = next(p for p in base['pages'] if p['pdf_page'] == correction['pdf_page'])
    if not packet['test_only'] and not page.get('image_path'):
        _fail('revision_confirmation_scope', 'Actual transcription corrections require a committed source page image.')
    if page.get('image_path') and (image_path != outputs.get(page['image_path'])
                                 or question['image_sha256'] != page.get('image_sha256')):
        _fail('revision_confirmation_scope', 'The confirmation image must be this base candidate physical page image.')
    if table_cell_slice is not None:
        _check_cell_page_box(table_cell_slice['page_bbox'], image_path)
    inputs.append(_reference(correction['correction_id'] + ':image', image_path))
    return inputs


def _inventory(candidate: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    if all(page.get('image_path') for page in candidate['pages']):
        from source_ocr import _inventory as build_inventory
        return build_inventory(candidate['source']['file'], candidate['source']['sha256'],
                               candidate['pages'], candidate['blocks'])
    from source_text import _build_inventory
    return _build_inventory(job, candidate['pages'], candidate['blocks'])


def _materialize(request_path: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, bytes], list[dict[str, str]]]:
    request = load_workflow_request(request_path, 'source_revision_import_request')
    for key in ('manifest_path', 'base_stage_manifest_path', 'corrections_path'):
        request[key] = str(resolve_local_path(request[key], require_exists=True))
    registration = validate_job_manifest(Path(request['manifest_path']))
    job = registration['manifest']
    base_path = Path(request['base_stage_manifest_path'])
    from source_review import _validate_candidate
    base, outputs, base_record = _validate_candidate(base_path, job)
    if [p['pdf_page'] for p in base['pages']] != list(range(1, job['physical_pages'] + 1)):
        _fail('revision_pages_incomplete', 'The base must retain every registered physical page in order.')
    packet = load_workflow_request(Path(request['corrections_path']), 'source_revision_corrections')
    if packet['source_sha256'] != job['source_sha256'] or packet['base_stage_manifest_sha256'] != hash_file(base_path):
        _fail('revision_identity_mismatch', 'Correction source or base-stage hash differs from this registered job.')
    if (packet['test_only'] and (base['input_kind'] != 'synthetic' or not request['allow_controlled_test'])
            or not packet['test_only'] and (base['input_kind'] != 'user_provided' or base['producer']['execution_kind'] != 'actual_local')):
        _fail('revision_evidence_invalid', 'Synthetic confirmations and actual user source evidence cannot be mixed or relabeled.')
    inputs = artifact_inputs(Path(request['manifest_path']), registration)
    inputs.extend([_reference('base_stage_manifest', base_path), _reference('revision_request', request_path),
                   _reference('corrections', Path(request['corrections_path']))])
    by_id = {b['block_id']: b for b in base['blocks']}
    _validate_cell_splits(packet['corrections'], by_id)
    consumed: set[str] = set()
    ids: set[str] = set()
    clauses: set[str] = set()
    cells: set[tuple[str, str, str]] = set()
    replacements: dict[str, list[dict[str, Any]]] = {}
    insertions: dict[tuple[int, int], list[tuple[int, dict[str, Any]]]] = {}
    insertion_anchors: set[str] = set()
    mapping = {block_id: [block_id] for block_id in by_id}
    corrected: list[dict[str, Any]] = []
    for correction in packet['corrections']:
        cid = correction['correction_id']
        cell = correction.get('table_cell')
        cell_slice = correction.get('table_cell_slice')
        cell_key = (cell['table_id'], cell['row_key'], cell['column_key']) if cell else None
        if cid in ids or (cell_key is None and correction['clause_id'] in clauses) or (cell_key is not None and cell_key in cells):
            _fail('revision_duplicate_correction', 'Correction identities and table cells must be unique within this import.')
        ids.add(cid)
        if cell_key is None:
            clauses.add(correction['clause_id'])
        else:
            cells.add(cell_key)
        old_ids = [b['block_id'] for b in correction['original_blocks']]
        if len(set(old_ids)) != len(old_ids) or (cell_slice is None and consumed.intersection(old_ids)):
            _fail('revision_overlap', 'Original source blocks cannot be duplicated or consumed by overlapping corrections.')
        if any(block_id not in by_id or by_id[block_id]['source']['pdf_page'] != correction['pdf_page'] for block_id in old_ids):
            _fail('revision_scope_mismatch', 'Correction blocks must exist on the declared physical page.')
        page_ids: list[str] = next((p['block_ids'] for p in base['pages'] if p['pdf_page'] == correction['pdf_page']), [])
        if not any(p['pdf_page'] == correction['pdf_page'] for p in base['pages']):
            _fail('revision_scope_mismatch', 'Correction page is outside the registered physical pages.')
        if correction['operation'] == 'replace':
            position = page_ids.index(old_ids[0])
            if page_ids[position:position + len(old_ids)] != old_ids:
                _fail('revision_scope_mismatch', 'Reconstructed original blocks must be in contiguous page reading order.')
            template = by_id[old_ids[0]]
        else:
            before_id, after_id = correction['before_block_id'], correction['after_block_id']
            if (before_id is not None and before_id not in page_ids
                    or after_id is not None and after_id not in page_ids):
                _fail('revision_scope_mismatch', 'Insertion anchors must belong to the declared page.')
            position = page_ids.index(before_id) + 1 if before_id is not None else 0
            expected_after = page_ids[position] if position < len(page_ids) else None
            if after_id != expected_after:
                _fail('revision_scope_mismatch', 'Insertion anchors must identify one adjacent original-source gap.')
            template = by_id[before_id if before_id is not None else after_id]
            insertion_anchors.update(x for x in (before_id, after_id) if x is not None)
        for original in correction['original_blocks']:
            if sha256_bytes(by_id[original['block_id']]['original_text'].encode('utf-8')) != original['text_sha256']:
                _fail('revision_original_changed', 'A declared original source block text hash is wrong.')
        inputs.extend(_confirmation(correction, packet, base, base_path, outputs))
        block = deepcopy(template)
        block_id = 'B-' + sha256_bytes(canonical_json([packet['base_stage_manifest_sha256'], cid, correction]))[:20]
        if block_id in by_id or any(c['new_block_id'] == block_id for c in corrected):
            _fail('revision_id_collision', 'Corrected source identity collides with existing content.')
        block.update(block_id=block_id, original_text=correction['replacement_text'], quality_status='candidate_unreviewed',
                     evidence_refs=['base-stage:' + packet['base_stage_manifest_sha256'], 'source-correction:' + cid])
        block.pop('confidence', None)
        block['source'].update(bbox=None, locator=f"PDF page {correction['pdf_page']}; manual transcription correction {cid}")
        if correction['operation'] == 'replace':
            replacements.setdefault(old_ids[0], []).append(block)
        else:
            gap_key = (correction['pdf_page'], position)
            entries = insertions.setdefault(gap_key, [])
            if any(order == correction['insert_order'] for order, _ in entries):
                _fail('revision_overlap', 'An insertion gap cannot have duplicate sequence positions.')
            entries.append((correction['insert_order'], block))
        if cell_slice is not None:
            block['source']['bbox'] = cell_slice['page_bbox']
            if old_ids[0] not in consumed:
                mapping[old_ids[0]] = []
            mapping[old_ids[0]].append(block_id)
        else:
            for old_id in old_ids:
                mapping[old_id] = [block_id]
        consumed.update(old_ids)
        corrected.append({'correction_id': cid, 'clause_id': correction['clause_id'], 'pdf_page': correction['pdf_page'],
                          'old_block_ids': old_ids, 'new_block_id': block_id,
                          'replacement_text_sha256': sha256_bytes(correction['replacement_text'].encode('utf-8')),
                          'confirmation': correction['confirmation'], 'human_transcription_confirmed': not packet['test_only']})
        if cell is not None:
            corrected[-1]['table_cell'] = cell
        if cell_slice is not None:
            corrected[-1]['table_cell_slice'] = cell_slice
    if insertion_anchors.intersection(consumed):
        _fail('revision_overlap', 'Insertion anchors cannot also be replaced or reconstructed in the same revision.')
    for entries in insertions.values():
        if sorted(order for order, _ in entries) != list(range(1, len(entries) + 1)):
            _fail('revision_insert_order_invalid', 'Insertions into one gap require consecutive positions starting at one.')
    pages = deepcopy(base['pages'])
    blocks = []
    retained = []
    for page in pages:
        page_blocks: list[dict[str, Any]] = []
        structural_change = any((len(c['old_block_ids']) != 1 or 'table_cell_slice' in c)
                                and c['pdf_page'] == page['pdf_page'] for c in corrected)
        for position in range(len(page['block_ids']) + 1):
            page_blocks.extend(block for _, block in sorted(insertions.get((page['pdf_page'], position), []), key=lambda x: x[0]))
            if position == len(page['block_ids']):
                continue
            old_id = page['block_ids'][position]
            if old_id in replacements:
                page_blocks.extend(replacements[old_id])
            elif old_id not in consumed:
                page_blocks.append(deepcopy(by_id[old_id]))
        for order, block in enumerate(page_blocks, 1):
            old_order = block['read_order']
            if structural_change:
                block['read_order'] = order
            if block['block_id'] in by_id:
                retained.append({'block_id': block['block_id'], 'old_read_order': old_order, 'new_read_order': block['read_order']})
        page['block_ids'] = [b['block_id'] for b in page_blocks]
        blocks.extend(page_blocks)
    candidate = deepcopy(base)
    candidate.update(pages=pages, blocks=blocks, producer={'kind': 'revision', 'component': 'esa-source-revision',
        'component_version': '1.0', 'execution_kind': 'controlled_test' if packet['test_only'] else 'actual_local'})
    candidate['limitations'] = list(dict.fromkeys([*candidate['limitations'], 'manual_transcription_only_not_source_approved']))
    validate_workflow_document(candidate, 'source_candidates')
    from source_review import _validate_candidate_shape
    _validate_candidate_shape(candidate, job)
    report = {'schema_version': '1.0', 'source_sha256': job['source_sha256'],
              'base_stage_manifest_path': str(base_path), 'base_stage_manifest_sha256': hash_file(base_path),
              'base_candidates_sha256': hash_file(outputs['candidates.json']), 'base_producer': base['producer'],
              'operation_kind': 'manual_transcription', 'test_only': packet['test_only'],
              'human_reviewed': False, 'source_complete': False, 'pass_eligible': False,
              'corrections': corrected, 'retained_blocks': retained,
              'old_to_new_blocks': [{'old_block_id': old_id, 'new_block_ids': new_ids} for old_id, new_ids in mapping.items()]}
    preview = ['# Manual transcription revision candidates', '', 'Unreviewed draft; not OCR execution, source approval or H1 freeze.', '']
    for correction in corrected:
        block = next(b for b in blocks if b['block_id'] == correction['new_block_id'])
        heading = f"## {correction['clause_id']} · PDF page {correction['pdf_page']}"
        if 'table_cell' in correction:
            cell = correction['table_cell']
            heading += f" · {cell['table_id']} · {cell['row_key']} · {cell['column_key']}"
        preview.extend([heading, '', block['original_text'], ''])
    files = {'request.json': canonical_json(request), 'corrections.json': canonical_json(packet),
             'candidates.json': canonical_json(candidate), 'revision-report.json': canonical_json(report),
             'inventory.json': canonical_json(_inventory(candidate, job)),
             'preview.md': '\n'.join(preview).encode('utf-8')}
    for page in pages:
        if page.get('image_path'):
            files[page['image_path']] = outputs[page['image_path']].read_bytes()
    return job, request, files, inputs


def revalidate_revision(stage_dir: Path, record: dict[str, Any], hashes: dict[str, str]) -> None:
    """Recompute every revision artifact and declared input before any consumer can use it."""
    key = str(stage_dir.resolve())
    if key in _RELOADING.get():
        _fail('revision_cycle', 'Source revision ancestry cannot contain a cycle.')
    token = _RELOADING.set((*_RELOADING.get(), key))
    try:
        paths = [item['path'] for item in record['inputs'] if item['role'] == 'revision_request']
        if len(paths) != 1:
            _fail('revision_inputs_invalid', 'A revision must bind exactly one original import request.')
        _, request, files, inputs = _materialize(Path(paths[0]))
        if (request['stage_id'] != stage_dir.name or request_sha256(request) != record['request_sha256']
                or inputs != record['inputs'] or set(files) != set(hashes)):
            _fail('revision_recomputation_mismatch', 'Revision identity, inputs or required artifacts differ from recomputation.')
        if any((stage_dir / name).read_bytes() != contents for name, contents in files.items()):
            _fail('revision_recomputation_mismatch', 'Revision outputs differ from their exact original evidence and confirmations.')
    finally:
        _RELOADING.reset(token)


def load_revision_stage(path: Path, *, allow_controlled_test: bool = False) -> dict[str, Any]:
    """Load a recomputed revision, enforcing explicit test-only consumption."""
    stage = validate_stage(path, expected_stage_type='source_revision')
    report = load_json(stage['output_paths']['revision-report.json'])
    if report['test_only'] and not allow_controlled_test:
        _fail('controlled_test_forbidden', 'A synthetic revision requires explicit controlled-test consumption.')
    return stage


def _import(path: Path) -> dict[str, Any]:
    request = load_workflow_request(path, 'source_revision_import_request')
    registration = validate_job_manifest(resolve_local_path(request['manifest_path'], require_exists=True))
    target = resolve_stage_directory(registration['manifest'], request['stage_id'])
    if target.exists():
        _fail('stage_conflict', 'Revision stages cannot be overwritten; use a new stage_id.')
    job, request, files, inputs = _materialize(path)
    verify_stage_inputs({'manifest_path': request['manifest_path'], 'manifest': job}, inputs)
    record = {'schema_version': '1.0', 'stage_type': 'source_revision', 'job_id': job['job_id'],
              'input_identity': job['input_identity'], 'stage_id': request['stage_id'], 'source_sha256': job['source_sha256'],
              'request_sha256': request_sha256(request), 'inputs': inputs, 'status': 'complete',
              'outputs': [{'path': name, 'sha256': sha256_bytes(contents)} for name, contents in sorted(files.items())]}
    record['manifest_sha256'] = stage_manifest_sha256(record)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir()
    for name, contents in files.items():
        write_new_file(target / name, contents)
    write_new_file(target / 'stage-manifest.json', canonical_json(record))
    load_revision_stage(target / 'stage-manifest.json', allow_controlled_test=request['allow_controlled_test'])
    return {'status': 'complete', 'code': 'imported', 'output_files': sorted([*files, 'stage-manifest.json'])}


def main(argv: list[str] | None = None) -> int:
    configure_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest='operation', required=True)
    for operation in ('import', 'validate'):
        subs.add_parser(operation).add_argument('--request', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        path = resolve_local_path(str(args.request.absolute()), require_exists=True)
        if args.operation == 'import':
            result = _import(path)
        else:
            request = load_workflow_request(path, 'source_revision_validate_request')
            stage = load_revision_stage(resolve_local_path(request['stage_manifest_path'], require_exists=True),
                                        allow_controlled_test=request['allow_controlled_test'])
            result = {'status': 'complete', 'code': 'validated', 'stage_id': stage['manifest']['stage_id']}
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except ContractError as error:
        status = 'conflict' if error.code in {'stage_conflict', 'input_changed', 'revision_recomputation_mismatch'} else 'rejected'
        print(json.dumps({'status': status, 'code': error.code, 'output_files': []}, sort_keys=True))
        return 4 if status == 'conflict' else 3
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        print(json.dumps({'status': 'rejected', 'code': 'filesystem_or_manifest_error', 'output_files': []}))
        return 3


if __name__ == '__main__':
    raise SystemExit(main())
