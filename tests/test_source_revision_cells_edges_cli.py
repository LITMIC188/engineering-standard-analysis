"""Table-cell evidence rejection through the public source revision CLI."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from tests import test_source_review_cli as review_fixture
from tests import test_source_revision_cli as revision_fixture


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def save(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


class SourceRevisionCellEvidenceTests(unittest.TestCase):
    def prepare(self, root: Path) -> tuple[dict, dict, dict, dict]:
        fixture = revision_fixture.SourceRevisionCliTests()
        request, packet, _ = fixture.prepare(root)
        base = review_fixture.SourceReviewCliTests().controlled_candidate_stage(
            Path(request['base_stage_manifest_path']), 'cell-evidence-base',
            ['11/4\n21/2'], split_first_block=True)
        original = json.loads((base.parent / 'candidates.json').read_text(encoding='utf-8'))
        request['base_stage_manifest_path'] = str(base)
        packet['base_stage_manifest_sha256'] = digest(base.read_bytes())
        template = packet['corrections'][0]
        question = json.loads(Path(template['confirmation']['question_path']).read_text(encoding='utf-8'))
        question.update(clause_id='B', base_stage_manifest_sha256=packet['base_stage_manifest_sha256'])
        question.pop('raw_text', None)
        question.pop('image_transcription_draft', None)
        packet['corrections'] = []
        entries = []
        cell_blocks = sorted((b for b in original['blocks'] if b['source']['pdf_page'] == 1),
                             key=lambda b: b['read_order'])
        for i, (row, text) in enumerate([('DN 32', '1 1/4'), ('DN 65', '2 1/2')]):
            block = cell_blocks[i]
            correction = deepcopy(template)
            cell = {'table_id': 'B.1', 'row_key': row, 'column_key': 'NPS'}
            correction.update(correction_id=f'cell-{i + 1}', clause_id='B', table_cell=cell,
                              replacement_text=text, original_blocks=[{'block_id': block['block_id'],
                              'text_sha256': digest(block['original_text'].encode('utf-8'))}])
            packet['corrections'].append(correction)
            entries.append({'correction_id': correction['correction_id'], 'clause_id': 'B',
                            'table_cell': deepcopy(cell), 'block_id': block['block_id'],
                            'raw_text': block['original_text'], 'transcription': text})
        question['table_cell_confirmations'] = entries
        question['options'][0]['proposed_decision'] = {
            'source_character_error_confirmed': True,
            'accepted_cell_correction_ids': ['cell-1', 'cell-2']}
        self.bind(request, packet, question)
        return request, packet, question, original

    def bind(self, request: dict, packet: dict, question: dict) -> None:
        refs = packet['corrections'][0]['confirmation']
        qpath, rpath = Path(refs['question_path']), Path(refs['response_path'])
        save(qpath, question)
        response = json.loads(rpath.read_text(encoding='utf-8'))
        response.update(question_sha256=digest(qpath.read_bytes()),
                        accepted_decision=question['options'][0]['proposed_decision'])
        save(rpath, response)
        for correction in packet['corrections']:
            correction['confirmation'].update(question_sha256=digest(qpath.read_bytes()),
                                               response_sha256=digest(rpath.read_bytes()))
        save(Path(request['corrections_path']), packet)

    def test_malformed_cell_confirmation_returns_structured_rejection(self) -> None:
        for invalid in ({'cell-1': 'not a list'}, ['not an object']):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory(prefix='esa-cell-edge-') as directory:
                root = Path(directory)
                request, packet, question, _ = self.prepare(root)
                question['table_cell_confirmations'] = invalid
                self.bind(request, packet, question)
                result = revision_fixture.SourceRevisionCliTests().invoke(
                    'source_revision.py', 'import', request, root, expected=3)
                self.assertEqual(result['code'], 'revision_confirmation_invalid')
                self.assertFalse((Path(request['base_stage_manifest_path']).parent.parent / request['stage_id']).exists())

    def test_cell_evidence_mismatch_cannot_create_a_revision(self) -> None:
        cases = {
            'table': 'revision_confirmation_scope', 'row': 'revision_confirmation_scope',
            'column': 'revision_confirmation_scope', 'confirmed_old_text': 'revision_confirmation_scope',
            'confirmed_block': 'revision_confirmation_scope', 'replacement': 'revision_confirmation_scope',
            'missing_acceptance': 'revision_confirmation_scope', 'unknown_acceptance': 'revision_confirmation_scope',
            'duplicate_acceptance': 'revision_confirmation_scope', 'original_hash': 'revision_original_changed',
            'duplicate_cell': 'revision_duplicate_correction', 'overlapping_block': 'revision_overlap',
            'image_changed': 'revision_confirmation_changed', 'response_changed': 'revision_confirmation_changed',
        }
        for case, code in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory(prefix='esa-cell-reject-') as directory:
                root = Path(directory)
                request, packet, question, _ = self.prepare(root)
                correction = packet['corrections'][0]
                entry = question['table_cell_confirmations'][0]
                decision = question['options'][0]['proposed_decision']
                if case in {'table', 'row', 'column'}:
                    key = {'table': 'table_id', 'row': 'row_key', 'column': 'column_key'}[case]
                    correction['table_cell'][key] = 'Wrong location'
                elif case == 'confirmed_old_text':
                    entry['raw_text'] = 'Unrelated original text'
                elif case == 'confirmed_block':
                    entry['block_id'] = 'B-' + '0' * 20
                elif case == 'replacement':
                    correction['replacement_text'] = '999'
                elif case == 'missing_acceptance':
                    decision['accepted_cell_correction_ids'] = ['cell-2']
                elif case == 'unknown_acceptance':
                    decision['accepted_cell_correction_ids'].append('not-in-question')
                elif case == 'duplicate_acceptance':
                    decision['accepted_cell_correction_ids'].append('cell-1')
                elif case == 'original_hash':
                    correction['original_blocks'][0]['text_sha256'] = '0' * 64
                elif case == 'duplicate_cell':
                    packet['corrections'][1]['table_cell'] = deepcopy(correction['table_cell'])
                elif case == 'overlapping_block':
                    packet['corrections'][1]['original_blocks'] = deepcopy(correction['original_blocks'])
                self.bind(request, packet, question)
                if case == 'image_changed':
                    Path(question['image_path']).write_bytes(b'Changed image')
                elif case == 'response_changed':
                    path = Path(correction['confirmation']['response_path'])
                    path.write_bytes(path.read_bytes() + b'\n')
                result = revision_fixture.SourceRevisionCliTests().invoke(
                    'source_revision.py', 'import', request, root, expected=3)
                self.assertEqual(result['code'], code)
                self.assertFalse((Path(request['base_stage_manifest_path']).parent.parent / request['stage_id']).exists())

    def test_multiple_cells_preserve_base_and_other_blocks_and_remain_draft(self) -> None:
        with tempfile.TemporaryDirectory(prefix='esa-cell-preserve-') as directory:
            root = Path(directory)
            request, packet, _, original = self.prepare(root)
            base = Path(request['base_stage_manifest_path']).parent
            hashes = {path: digest(path.read_bytes()) for path in base.rglob('*') if path.is_file()}
            fixture = revision_fixture.SourceRevisionCliTests()
            fixture.invoke('source_revision.py', 'import', request, root)
            stage = base.parent / request['stage_id']
            revised = json.loads((stage / 'candidates.json').read_text(encoding='utf-8'))
            self.assertEqual([b['original_text'] for b in revised['blocks'][:2]], ['1 1/4', '2 1/2'])
            untouched = [b for b in original['blocks'] if b['source']['pdf_page'] != 1]
            self.assertEqual(revised['blocks'][2:], untouched)
            self.assertEqual(revised['pages'][1:], original['pages'][1:])
            self.assertEqual(revised['review_status'], 'unreviewed')
            self.assertFalse(revised['source_complete'])
            self.assertTrue(all(digest(path.read_bytes()) == value for path, value in hashes.items()))
            fixture.invoke('source_revision.py', 'validate', {'schema_version': '1.0',
                'stage_manifest_path': str(stage / 'stage-manifest.json'), 'allow_controlled_test': True}, root)
            image = Path(json.loads(Path(packet['corrections'][0]['confirmation']['question_path']).read_text(encoding='utf-8'))['image_path'])
            image.write_bytes(b'Changed after import')
            rejected = fixture.invoke('source_revision.py', 'validate', {'schema_version': '1.0',
                'stage_manifest_path': str(stage / 'stage-manifest.json'), 'allow_controlled_test': True}, root, expected=4)
            self.assertEqual(rejected['status'], 'conflict')

    def test_accepted_confirmation_cannot_include_a_cell_absent_from_this_packet(self) -> None:
        with tempfile.TemporaryDirectory(prefix='esa-cell-extra-') as directory:
            root = Path(directory)
            request, packet, question, _ = self.prepare(root)
            ghost = deepcopy(question['table_cell_confirmations'][0])
            ghost['correction_id'] = 'not-in-packet'
            question['table_cell_confirmations'].append(ghost)
            question['options'][0]['proposed_decision']['accepted_cell_correction_ids'].append('not-in-packet')
            self.bind(request, packet, question)
            result = revision_fixture.SourceRevisionCliTests().invoke(
                'source_revision.py', 'import', request, root, expected=3)
            self.assertEqual(result['code'], 'revision_confirmation_scope')


if __name__ == '__main__':
    unittest.main()
