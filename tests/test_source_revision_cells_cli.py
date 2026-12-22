from __future__ import annotations
import hashlib
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from tests import test_source_revision_cli as revision_fixture
from tests import test_source_review_cli as source_review_fixture
from tests.test_source_revision_cli import save

ROOT = Path(__file__).resolve().parents[1]

class SourceRevisionCellCliTests(unittest.TestCase):
    def prepare_split(self, root: Path) -> tuple[dict, dict, dict]:
        fixture = revision_fixture.SourceRevisionCliTests()
        request, packet, _ = fixture.prepare(root)
        raw = '0.003XDN0.0046XDN'
        base_path = source_review_fixture.SourceReviewCliTests().controlled_candidate_stage(
            Path(request['base_stage_manifest_path']), 'joined-row-base',
            [raw + '\nAdjacent unchanged text.'], split_first_block=True)
        original = json.loads((base_path.parent / 'candidates.json').read_bytes())
        original_id = original['pages'][0]['block_ids'][0]
        base_sha = revision_fixture.digest(base_path.read_bytes())
        request['base_stage_manifest_path'] = str(base_path)
        packet['base_stage_manifest_sha256'] = base_sha
        template = packet['corrections'][0]
        corrections = []
        accepted_cells = []
        for number, (label, text, start, end, box) in enumerate([
            ('AA', '0.003×DN', 0, 8, [0, 0, 0.5, 1]),
            ('B', '0.004 6×DN', 8, 17, [0.5, 0, 1, 1]),
        ], 1):
            cid = f'cell-{number}'
            location = {'table_id': '4', 'row_key': 'gas/bubbles per s', 'column_key': label}
            source_slice = {'start': start, 'end': end, 'page_bbox': box}
            corrections.append({**template, 'correction_id': cid, 'clause_id': 'Table 4',
                'original_blocks': [{'block_id': original_id, 'text_sha256': revision_fixture.digest(raw.encode())}],
                'replacement_text': text, 'table_cell': location, 'table_cell_slice': source_slice})
            accepted_cells.append({'correction_id': cid, 'clause_id': 'Table 4', 'table_cell': location,
                'table_cell_slice': source_slice, 'block_id': original_id, 'raw_text': raw[start:end],
                'transcription': text})
        question = json.loads(Path(template['confirmation']['question_path']).read_bytes())
        decision = {'source_character_error_confirmed': True, 'accepted_cell_correction_ids': ['cell-1', 'cell-2']}
        question.update(clause_id='Table 4', base_stage_manifest_sha256=base_sha,
                        table_cell_confirmations=accepted_cells,
                        options=[{'choice': '1', 'proposed_decision': decision}])
        packet['corrections'] = corrections
        return request, packet, question

    def bind_split(self, request: dict, packet: dict, question: dict) -> None:
        first = packet['corrections'][0]
        revision_fixture.SourceRevisionCliTests().refresh_confirmation(first, question)
        for correction in packet['corrections'][1:]:
            correction['confirmation'] = deepcopy(first['confirmation'])
        save(Path(request['corrections_path']), packet)

    def test_import_splits_a_joined_ocr_row_into_confirmed_cells(self):
        with tempfile.TemporaryDirectory(prefix='esa-cell-split-') as directory:
            root = Path(directory)
            fixture = revision_fixture.SourceRevisionCliTests()
            request, packet, question = self.prepare_split(root)
            self.bind_split(request, packet, question)
            base_path = Path(request['base_stage_manifest_path'])
            candidates_path = base_path.parent / 'candidates.json'
            original_bytes = candidates_path.read_bytes()
            original = json.loads(original_bytes)
            original_id = original['pages'][0]['block_ids'][0]
            accepted_cells = question['table_cell_confirmations']

            fixture.invoke('source_revision.py', 'import', request, root)
            stage = base_path.parent.parent / request['stage_id']
            fixture.invoke('source_revision.py', 'validate', {'schema_version': '1.0',
                'stage_manifest_path': str(stage / 'stage-manifest.json'), 'allow_controlled_test': True}, root)
            candidate = json.loads((stage / 'candidates.json').read_bytes())
            report = json.loads((stage / 'revision-report.json').read_bytes())
            blocks = {block['block_id']: block for block in candidate['blocks']}
            page_ids = candidate['pages'][0]['block_ids']
            self.assertEqual([blocks[bid]['original_text'] for bid in page_ids],
                             ['0.003×DN', '0.004 6×DN', 'Adjacent unchanged text.'])
            self.assertEqual([blocks[bid]['read_order'] for bid in page_ids], [1, 2, 3])
            self.assertEqual([blocks[bid]['source']['bbox'] for bid in page_ids[:2]],
                             [[0, 0, 0.5, 1], [0.5, 0, 1, 1]])
            self.assertIn({'old_block_id': original_id, 'new_block_ids': page_ids[:2]}, report['old_to_new_blocks'])
            self.assertEqual([row['table_cell_slice'] for row in report['corrections']],
                             [row['table_cell_slice'] for row in accepted_cells])
            self.assertEqual(candidates_path.read_bytes(), original_bytes)
            self.assertEqual(candidate['pages'][1], original['pages'][1])
            self.assertFalse(candidate['source_complete'])
            self.assertEqual(candidate['review_status'], 'unreviewed')

            observed = json.loads((stage / 'inventory.json').read_bytes())
            expected = deepcopy(observed)
            expected.update({k: candidate[k] for k in ('job_id', 'input_identity', 'standard_id', 'edition')})
            for domain in expected['domains'].values():
                domain['items'] = [item for item in domain['items'] if item['status'] == 'candidate'
                                   and (item['kind'] == 'pages'
                                        or set(item['source']['block_ids']).isdisjoint(page_ids[:2]))]
                domain['status'] = 'candidate' if domain['items'] else 'empty'
            save(root / 'split-expected.json', expected)
            save(root / 'split-risks.json', {'schema_version': '1.0', 'source_sha256': candidate['source']['sha256'],
                'blocks': [{'block_id': bid, 'risk_tier': 'engineering', 'rationale': 'Synthetic engineering route.'}
                           for bid in blocks]})
            review_stage = stage.parent / 'split-review'
            fixture.invoke('source_review.py', None, {'schema_version': '1.0',
                'manifest_path': request['manifest_path'], 'stage_id': review_stage.name,
                'candidate_stage_manifest_path': str(stage / 'stage-manifest.json'),
                'expected_inventory_path': str(root / 'split-expected.json'),
                'risk_map_path': str(root / 'split-risks.json')}, root)
            cards = json.loads((review_stage / 'cards.json').read_bytes())['cards']
            self.assertFalse(any(card['category'].startswith('observed_item_')
                                 and not set(card['affected_block_ids']).isdisjoint(page_ids[:2])
                                 for card in cards), cards)
            fixture.invoke('source_advance.py', 'advance', {'schema_version': '1.0',
                'manifest_path': request['manifest_path'], 'stage_id': 'split-advance',
                'candidate_stage_manifest_path': str(stage / 'stage-manifest.json'),
                'review_stage_manifest_path': str(review_stage / 'stage-manifest.json'),
                'allow_controlled_test': True}, root, expected=2)
            snapshot = json.loads((stage.parent / 'split-advance/machine-snapshot.json').read_bytes())
            self.assertTrue(set(page_ids[:2]) <= set(snapshot['blocked_block_ids']))
            self.assertFalse(snapshot['source_complete'])

    def test_rejects_split_that_drops_duplicates_or_moves_source_content(self):
        variants = {
            'gap': ({'start': 9}, 'revision_cell_scope'),
            'overlap': ({'start': 7}, 'revision_cell_scope'),
            'incomplete': ({'end': 16}, 'revision_cell_scope'),
            'outside_page': ({'page_bbox': [0.5, 0, 1.5, 1]}, 'revision_cell_scope'),
            'overlapping_boxes': ({'page_bbox': [0.25, 0, 1, 1]}, 'revision_cell_scope'),
            'changed_confirmed_box': ({'page_bbox': [0.6, 0, 1, 1]}, 'revision_confirmation_scope'),
        }
        for name, (change, code) in variants.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory(prefix='esa-cell-split-edge-') as directory:
                root = Path(directory)
                request, packet, question = self.prepare_split(root)
                correction = packet['corrections'][1]
                correction['table_cell_slice'] = {**correction['table_cell_slice'], **change}
                if name != 'changed_confirmed_box':
                    entry = question['table_cell_confirmations'][1]
                    entry['table_cell_slice'] = correction['table_cell_slice']
                    start, end = change.get('start', 8), change.get('end', 17)
                    entry['raw_text'] = '0.003XDN0.0046XDN'[start:end]
                self.bind_split(request, packet, question)
                result = revision_fixture.SourceRevisionCliTests().invoke(
                    'source_revision.py', 'import', request, root, expected=3)
                self.assertEqual(result['code'], code)
                stage = Path(request['base_stage_manifest_path']).parent.parent / request['stage_id']
                self.assertFalse(stage.exists())

    def test_cell_replace_preserves_literal_and_requires_exact_cell_confirmation(self):
        temporary = tempfile.TemporaryDirectory(prefix='esa-cell-')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        fixture = revision_fixture.SourceRevisionCliTests()
        request, packet, original = fixture.prepare(root)
        old_base = Path(request['base_stage_manifest_path'])
        base_path = source_review_fixture.SourceReviewCliTests().controlled_candidate_stage(
            old_base, 'cell-confirmation-base', ['1 Scope\nThis is a complete synthetic source page.'],
            split_first_block=True)
        request['base_stage_manifest_path'] = str(base_path)
        packet['base_stage_manifest_sha256'] = hashlib.sha256(base_path.read_bytes()).hexdigest()
        original = json.loads((base_path.parent / 'candidates.json').read_text(encoding='utf-8'))
        correction = packet['corrections'][0]
        block = original['blocks'][0]
        cell = {'table_id': 'B.1', 'row_key': 'DN 8', 'column_key': 'Plastic pipe end'}
        correction.update(clause_id='Annex B', table_cell=cell, replacement_text='—')
        second_block = original['blocks'][-1]
        second_cell = {'table_id': 'B.1', 'row_key': 'DN 32', 'column_key': 'NPS'}
        second_correction = deepcopy(correction)
        second_correction.update(correction_id='correction-2', table_cell=second_cell,
            original_blocks=[{'block_id': second_block['block_id'],
                'text_sha256': hashlib.sha256(second_block['original_text'].encode('utf-8')).hexdigest()}],
            replacement_text='1 1/4')
        packet['corrections'].append(second_correction)
        question_path = Path(correction['confirmation']['question_path'])
        question = json.loads(question_path.read_text(encoding='utf-8'))
        question['clause_id'] = 'Annex B'
        question['base_stage_manifest_sha256'] = packet['base_stage_manifest_sha256']
        question['raw_text'] = block['original_text']
        correction['original_blocks'][0]['text_sha256'] = hashlib.sha256(block['original_text'].encode('utf-8')).hexdigest()
        question['table_cell_confirmations'] = [
            {'correction_id': correction['correction_id'], 'clause_id': 'Annex B', 'table_cell': cell,
             'block_id': block['block_id'], 'raw_text': block['original_text'], 'transcription': '—'},
            {'correction_id': second_correction['correction_id'], 'clause_id': 'Annex B', 'table_cell': second_cell,
             'block_id': second_block['block_id'], 'raw_text': second_block['original_text'], 'transcription': '1 1/4'}]
        decision = {'source_character_error_confirmed': True,
            'accepted_cell_correction_ids': ['correction-1', 'correction-2']}
        question['options'][0]['proposed_decision'] = decision
        save(question_path, question)
        response_path = Path(correction['confirmation']['response_path'])
        response = json.loads(response_path.read_text(encoding='utf-8'))
        response.update(question_sha256=hashlib.sha256(question_path.read_bytes()).hexdigest(), accepted_decision=decision)
        save(response_path, response)
        correction['confirmation']['question_sha256'] = hashlib.sha256(question_path.read_bytes()).hexdigest()
        correction['confirmation']['response_sha256'] = hashlib.sha256(response_path.read_bytes()).hexdigest()
        second_correction['confirmation'] = deepcopy(correction['confirmation'])
        save(Path(request['corrections_path']), packet)
        fixture.invoke('source_revision.py', 'import', request, root)
        stage = Path(request['base_stage_manifest_path']).parent.parent / request['stage_id']
        revised = json.loads((stage / 'candidates.json').read_text(encoding='utf-8'))
        report = json.loads((stage / 'revision-report.json').read_text(encoding='utf-8'))
        self.assertEqual(revised['blocks'][0]['original_text'], '—')
        self.assertEqual(revised['blocks'][1]['original_text'], '1 1/4')
        self.assertEqual(report['corrections'][0]['table_cell'], cell)
        self.assertEqual(report['corrections'][1]['table_cell'], second_cell)
        fixture.invoke('source_revision.py', 'validate', {'schema_version': '1.0',
            'stage_manifest_path': str(stage / 'stage-manifest.json'), 'allow_controlled_test': True}, root)

        fraction_id = report['corrections'][1]['new_block_id']
        followup_base = stage / 'stage-manifest.json'
        followup_hash = hashlib.sha256(followup_base.read_bytes()).hexdigest()
        followup = deepcopy(correction)
        followup.update(correction_id='correction-3', replacement_text='−', original_blocks=[{
            'block_id': revised['blocks'][0]['block_id'],
            'text_sha256': hashlib.sha256('—'.encode('utf-8')).hexdigest(),
        }])
        followup['confirmation'].update(
            question_path=str(root / 'followup-question.json'), response_path=str(root / 'followup-response.json'))
        followup_decision = {'source_character_error_confirmed': True, 'accepted_cell_correction_ids': ['correction-3']}
        save(Path(followup['confirmation']['response_path']), response)
        fixture.refresh_confirmation(followup, {
            **question, 'question_id': 'SYNTHETIC-SOURCE-002', 'base_stage_manifest_sha256': followup_hash,
            'raw_text': '—', 'options': [{'choice': '1', 'proposed_decision': followup_decision}],
            'table_cell_confirmations': [{
                'correction_id': 'correction-3', 'clause_id': 'Annex B', 'table_cell': cell,
                'block_id': revised['blocks'][0]['block_id'], 'raw_text': '—', 'transcription': '−',
            }],
        }, response_updates={'question_id': 'SYNTHETIC-SOURCE-002'})
        followup_packet = root / 'followup-corrections.json'
        save(followup_packet, {
            **packet, 'base_stage_manifest_sha256': followup_hash, 'corrections': [followup],
        })
        fixture.invoke('source_revision.py', 'import', {
            **request, 'stage_id': 'revision-cell-followup', 'base_stage_manifest_path': str(followup_base),
            'corrections_path': str(followup_packet),
        }, root)
        stage = stage.parent / 'revision-cell-followup'
        revised = json.loads((stage / 'candidates.json').read_text(encoding='utf-8'))
        report = json.loads((stage / 'revision-report.json').read_text(encoding='utf-8'))
        self.assertEqual(revised['blocks'][1]['block_id'], fraction_id)
        observed = json.loads((stage / 'inventory.json').read_text(encoding='utf-8'))
        expected = deepcopy(observed)
        expected.update({k: revised[k] for k in ('job_id', 'input_identity', 'standard_id', 'edition')})
        # A confirmed NPS fraction is a cell value, never a newly discovered chapter.
        expected['domains']['chapters']['items'] = [
            i for i in expected['domains']['chapters']['items'] if i['label'] != '1 1/4']
        for record in expected['domains'].values():
            record['status'] = 'candidate' if record['items'] else 'empty'
        save(root / 'cell-expected.json', expected)
        cell_ids = {fraction_id, report['corrections'][0]['new_block_id']}
        save(root / 'cell-risks.json', {'schema_version': '1.0',
            'source_sha256': revised['source']['sha256'], 'blocks': [
                {'block_id': b['block_id'], 'risk_tier': 'engineering' if b['block_id'] in cell_ids else 'ordinary',
                 'rationale': 'Synthetic table-cell engineering route.'} for b in revised['blocks']]})
        fixture.invoke('source_review.py', None, {'schema_version': '1.0',
            'manifest_path': request['manifest_path'], 'stage_id': 'cell-review',
            'candidate_stage_manifest_path': str(stage / 'stage-manifest.json'),
            'expected_inventory_path': str(root / 'cell-expected.json'),
            'risk_map_path': str(root / 'cell-risks.json')}, root)
        cards = json.loads((stage.parent / 'cell-review/cards.json').read_text(encoding='utf-8'))['cards']
        self.assertFalse(any((c.get('actual_location') or {}).get('label') == '1 1/4'
                             and c['category'].startswith('observed_item_') for c in cards), cards)
        fixture.invoke('source_advance.py', 'advance', {'schema_version': '1.0',
            'manifest_path': request['manifest_path'], 'stage_id': 'cell-advance',
            'candidate_stage_manifest_path': str(stage / 'stage-manifest.json'),
            'review_stage_manifest_path': str(stage.parent / 'cell-review/stage-manifest.json'),
            'allow_controlled_test': True}, root, expected=2)
        snapshot = json.loads((stage.parent / 'cell-advance/machine-snapshot.json').read_text(encoding='utf-8'))
        blocked = {x['block_id'] for x in snapshot['block_reasons'] if x['code'] == 'risk_not_ordinary'}
        self.assertTrue(cell_ids <= blocked)
        draft = json.loads((stage.parent / 'cell-advance/draft-input.json').read_text(encoding='utf-8'))
        self.assertFalse(cell_ids.intersection(draft['ready_for_draft']))
        self.assertFalse(draft['source_complete'])

if __name__ == '__main__':
    unittest.main()





