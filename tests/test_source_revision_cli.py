"""Public manual source revision boundaries, using explicitly synthetic confirmations."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests import test_source_advance_cli as source_fixture
from tests import test_sampling_cli as sampling_fixture

ROOT = Path(__file__).resolve().parents[1]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def save(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


class SourceRevisionCliTests(unittest.TestCase):
    def invoke(self, script: str, operation: str | None, request: dict, root: Path,
               *, expected: int = 0) -> dict:
        request_path = root / (request.get('stage_id', 'validation') + '-' + script + '.json')
        save(request_path, request)
        args = [sys.executable, '-X', 'utf8', str(ROOT / 'scripts' / script)]
        if operation:
            args.append(operation)
        result = subprocess.run([*args, '--request', str(request_path)], cwd=ROOT,
            capture_output=True, text=True, encoding='utf-8', env=os.environ.copy())
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def prepare(self, root: Path, *, input_kind: str = 'synthetic') -> tuple[dict, dict, dict]:
        manifest, base, _, candidates = source_fixture.SourceAdvanceCliTests().prepare_pipeline(
            root, second_page=True, input_kind=input_kind)
        block = candidates['blocks'][0]
        image = root / 'synthetic-confirmation.png'
        image.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII='))
        question_path = root / 'synthetic-question.json'
        question = {
            'question_id': 'SYNTHETIC-SOURCE-001', 'test_only': True,
            'source_sha256': candidates['source']['sha256'], 'standard_id': candidates['standard_id'],
            'edition': candidates['edition'], 'pdf_page': 1, 'clause_id': '1',
            'base_stage_manifest_sha256': digest(base.read_bytes()),
            'raw_text': block['original_text'], 'image_transcription_draft': '1 Corrected 5 ℃ requirement.',
            'image_path': str(image), 'image_sha256': digest(image.read_bytes()),
            'options': [{'choice': '1', 'proposed_decision': {'source_character_error_confirmed': True}}],
            'actual_user_reply': None,
        }
        save(question_path, question)
        response_path = root / 'synthetic-response.json'
        save(response_path, {'question_id': question['question_id'], 'question_sha256': digest(question_path.read_bytes()),
            'actual_user_reply': '1', 'accepted_decision': question['options'][0]['proposed_decision'],
            'human_confirmed': False, 'test_only': True, 'reviewer_id': 'synthetic-fixture'})
        correction = {'correction_id': 'correction-1', 'operation': 'replace', 'clause_id': '1', 'pdf_page': 1,
            'original_blocks': [{'block_id': block['block_id'], 'text_sha256': digest(block['original_text'].encode('utf-8'))}],
            'replacement_text': question['image_transcription_draft'],
            'confirmation': {'question_path': str(question_path), 'question_sha256': digest(question_path.read_bytes()),
                'response_path': str(response_path), 'response_sha256': digest(response_path.read_bytes())}}
        packet_path = root / 'corrections.json'
        packet = {'schema_version': '1.0', 'source_sha256': candidates['source']['sha256'],
            'base_stage_manifest_sha256': digest(base.read_bytes()), 'test_only': True, 'corrections': [correction]}
        save(packet_path, packet)
        request = {'schema_version': '1.0', 'manifest_path': str(manifest), 'stage_id': 'revision-001',
            'base_stage_manifest_path': str(base), 'corrections_path': str(packet_path), 'allow_controlled_test': True}
        return request, packet, candidates

    def test_import_and_validate_preserve_raw_pages_and_unmodified_blocks(self) -> None:
        with tempfile.TemporaryDirectory(prefix='esa-revision-') as directory:
            root = Path(directory)
            request, _, original = self.prepare(root)
            base = Path(request['base_stage_manifest_path']).parent
            before = {str(p): digest(p.read_bytes()) for p in base.rglob('*') if p.is_file()}
            self.invoke('source_revision.py', 'import', request, root)
            stage = base.parent / request['stage_id']
            revised = json.loads((stage / 'candidates.json').read_text(encoding='utf-8'))
            self.assertEqual([p['pdf_page'] for p in revised['pages']], [1, 2])
            self.assertEqual(revised['blocks'][1], original['blocks'][1])
            self.assertEqual(revised['blocks'][0]['original_text'], '1 Corrected 5 ℃ requirement.')
            self.assertNotEqual(revised['blocks'][0]['block_id'], original['blocks'][0]['block_id'])
            self.assertEqual(revised['producer']['kind'], 'revision')
            self.assertEqual(revised['producer']['component'], 'esa-source-revision')
            self.assertEqual(revised['review_status'], 'unreviewed')
            self.assertFalse(revised['source_complete'])
            inventory = json.loads((stage / 'inventory.json').read_text(encoding='utf-8'))
            headings = [i['label'] for i in inventory['domains']['chapters']['items'] if i['status'] == 'candidate']
            self.assertIn('1 Corrected 5 ℃ requirement.', headings)
            self.assertNotIn('1 Scope', headings)
            for p, expected_hash in before.items():
                self.assertEqual(digest(Path(p).read_bytes()), expected_hash)
            self.invoke('source_revision.py', 'validate', {'schema_version': '1.0',
                'stage_manifest_path': str(stage / 'stage-manifest.json'), 'allow_controlled_test': True}, root)

    def refresh_confirmation(self, correction: dict, question: dict, *, response_updates: dict | None = None) -> None:
        refs = correction['confirmation']
        question_path = Path(refs['question_path'])
        save(question_path, question)
        refs['question_sha256'] = digest(question_path.read_bytes())
        response_path = Path(refs['response_path'])
        response = json.loads(response_path.read_text(encoding='utf-8'))
        response.update(question_sha256=refs['question_sha256'], accepted_decision=question['options'][0]['proposed_decision'])
        response.update(response_updates or {})
        save(response_path, response)
        refs['response_sha256'] = digest(response_path.read_bytes())

    def test_insert_missing_clause_retains_full_page_mapping_and_existing_text(self) -> None:
        with tempfile.TemporaryDirectory(prefix='esa-revision-insert-') as directory:
            root = Path(directory)
            request, packet, original = self.prepare(root)
            correction = packet['corrections'][0]
            question = json.loads(Path(correction['confirmation']['question_path']).read_text(encoding='utf-8'))
            question.update(clause_id='1.1', image_transcription_draft='1.1 Missing pressure is 1.5 MPa.')
            question.update(before_block_id=original['blocks'][0]['block_id'], after_block_id=None, insert_order=1)
            question['options'][0]['proposed_decision'] = {'source_coverage_omission_confirmed': True}
            correction.update(operation='insert', clause_id='1.1', original_blocks=[],
                before_block_id=original['blocks'][0]['block_id'], after_block_id=None, insert_order=1,
                replacement_text=question['image_transcription_draft'])
            self.refresh_confirmation(correction, question)
            save(Path(request['corrections_path']), packet)
            self.invoke('source_revision.py', 'import', request, root)
            stage = Path(request['base_stage_manifest_path']).parent.parent / request['stage_id']
            revised = json.loads((stage / 'candidates.json').read_text(encoding='utf-8'))
            self.assertEqual(revised['blocks'][0], original['blocks'][0])
            self.assertEqual(revised['blocks'][1]['original_text'], '1.1 Missing pressure is 1.5 MPa.')
            self.assertEqual(revised['blocks'][1]['read_order'], 2)
            self.assertEqual(revised['blocks'][2], original['blocks'][1])
            self.assertEqual(revised['pages'][0]['block_ids'], [b['block_id'] for b in revised['blocks'][:2]])
            self.invoke('source_revision.py', 'validate', {'schema_version': '1.0',
                'stage_manifest_path': str(stage / 'stage-manifest.json'), 'allow_controlled_test': True}, root)

    def test_revision_flows_through_source_review_advance_and_requirement_draft(self) -> None:
        with tempfile.TemporaryDirectory(prefix='esa-revision-consume-') as directory:
            root = Path(directory)
            request, _, _ = self.prepare(root)
            self.invoke('source_revision.py', 'import', request, root)
            stage = Path(request['base_stage_manifest_path']).parent.parent / request['stage_id']
            revised = json.loads((stage / 'candidates.json').read_text(encoding='utf-8'))
            domains = {d: {'status': 'empty', 'items': []} for d in source_fixture.DOMAINS}
            domains['pages'] = {'status': 'candidate', 'items': [
                {'item_id': 'I-' + digest(str(p['pdf_page']).encode())[:20], 'kind': 'pages',
                 'label': f"Synthetic page {p['pdf_page']}", 'status': 'candidate', 'evidence_refs': [],
                 'source': {'sha256': revised['source']['sha256'], 'pdf_page': p['pdf_page'], 'block_ids': p['block_ids']}}
                for p in revised['pages']]}
            observed = json.loads((stage / 'inventory.json').read_text(encoding='utf-8'))
            headings = [i for i in observed['domains']['chapters']['items'] if i['status'] == 'candidate']
            domains['chapters'] = {'status': 'candidate', 'items': headings}
            inventory = {k: revised[k] for k in ('job_id', 'input_identity', 'standard_id', 'edition')}
            inventory.update(schema_version='1.0', source_sha256=revised['source']['sha256'], domains=domains)
            save(root / 'revision-expected.json', inventory)
            save(root / 'revision-risk.json', {'schema_version': '1.0', 'source_sha256': revised['source']['sha256'],
                'blocks': [{'block_id': b['block_id'], 'risk_tier': 'ordinary', 'rationale': 'Synthetic ordinary routing only'}
                           for b in revised['blocks']]})
            self.invoke('source_review.py', None, {'schema_version': '1.0', 'manifest_path': request['manifest_path'],
                'stage_id': 'revision-review', 'candidate_stage_manifest_path': str(stage / 'stage-manifest.json'),
                'expected_inventory_path': str(root / 'revision-expected.json'), 'risk_map_path': str(root / 'revision-risk.json')}, root)
            review_manifest = stage.parent / 'revision-review/stage-manifest.json'
            self.invoke('source_advance.py', 'advance', {'schema_version': '1.0', 'manifest_path': request['manifest_path'],
                'stage_id': 'revision-advance', 'candidate_stage_manifest_path': str(stage / 'stage-manifest.json'),
                'review_stage_manifest_path': str(review_manifest), 'allow_controlled_test': True}, root)
            advance = stage.parent / 'revision-advance'
            draft = json.loads((advance / 'draft-input.json').read_text(encoding='utf-8'))
            self.assertEqual(set(draft['ready_for_draft']), {b['block_id'] for b in revised['blocks']})
            self.assertTrue(draft['test_only'])
            self.assertEqual(draft['human_review_status'], 'unreviewed')
            self.assertFalse(draft['source_complete'])
            self.invoke('requirements_draft.py', 'export', {'schema_version': '1.0', 'manifest_path': request['manifest_path'],
                'stage_id': 'revision-requirements', 'candidate_stage_manifest_path': str(stage / 'stage-manifest.json'),
                'source_advance_manifest_path': str(advance / 'stage-manifest.json'), 'block_ids': draft['ready_for_draft'],
                'task_id': 'synthetic-revision-requirements', 'task_kind': 'requirements', 'source_mode': 'ready',
                'expected_producer': {'model': 'synthetic', 'effort': 'medium', 'role': 'requirements'}, 'allow_controlled_test': True}, root)
            task = json.loads((Path(request['manifest_path']).parent / 'workflow-stages/revision-requirements/task.json').read_text(encoding='utf-8'))
            self.assertIn('1 Corrected 5 ℃ requirement.', [block['original_text'] for block in task['blocks']])
            self.assertTrue(task['test_only'])

    def test_invalid_corrections_are_rejected_before_creating_a_stage(self) -> None:
        cases = {'source': 'revision_identity_mismatch', 'original_hash': 'revision_original_changed',
                 'page': 'revision_scope_mismatch', 'duplicate': 'revision_duplicate_correction',
                 'overlap': 'revision_overlap', 'unconfirmed_text': 'revision_confirmation_scope',
                 'synthetic_as_actual': 'revision_evidence_invalid', 'absent_answer': 'revision_confirmation_invalid',
                 'confirmed_block': 'revision_confirmation_scope'}
        for case, code in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory(prefix='esa-revision-reject-') as directory:
                root = Path(directory)
                request, packet, _ = self.prepare(root)
                correction = packet['corrections'][0]
                if case == 'source':
                    packet['source_sha256'] = '0' * 64
                elif case == 'original_hash':
                    correction['original_blocks'][0]['text_sha256'] = '0' * 64
                elif case == 'page':
                    correction['pdf_page'] = 2
                elif case == 'duplicate':
                    packet['corrections'].append(json.loads(json.dumps(correction)))
                elif case == 'overlap':
                    extra = json.loads(json.dumps(correction))
                    extra.update(correction_id='overlap-2', clause_id='2')
                    packet['corrections'].append(extra)
                elif case == 'unconfirmed_text':
                    correction['replacement_text'] = '1 Unconfirmed pressure is 500 MPa.'
                elif case == 'synthetic_as_actual':
                    packet['test_only'] = False
                else:
                    question = json.loads(Path(correction['confirmation']['question_path']).read_text(encoding='utf-8'))
                    if case == 'confirmed_block':
                        question['block_id'] = 'B-' + '0' * 20
                        self.refresh_confirmation(correction, question)
                    else:
                        self.refresh_confirmation(correction, question, response_updates={'actual_user_reply': ''})
                save(Path(request['corrections_path']), packet)
                result = self.invoke('source_revision.py', 'import', request, root, expected=3)
                self.assertEqual(result['code'], code)
                self.assertFalse((Path(request['base_stage_manifest_path']).parent.parent / request['stage_id']).exists())

    def test_existing_stage_and_self_consistent_unconfirmed_output_cannot_be_accepted(self) -> None:
        with tempfile.TemporaryDirectory(prefix='esa-revision-integrity-') as directory:
            root = Path(directory)
            request, _, _ = self.prepare(root)
            self.invoke('source_revision.py', 'import', request, root)
            stage = Path(request['base_stage_manifest_path']).parent.parent / request['stage_id']
            original_manifest = (stage / 'stage-manifest.json').read_bytes()
            result = self.invoke('source_revision.py', 'import', request, root, expected=4)
            self.assertEqual(result['code'], 'stage_conflict')
            self.assertEqual((stage / 'stage-manifest.json').read_bytes(), original_manifest)
            result = self.invoke('source_revision.py', 'validate', {'schema_version': '1.0',
                'stage_manifest_path': str(stage / 'stage-manifest.json'), 'allow_controlled_test': False}, root, expected=3)
            self.assertEqual(result['code'], 'controlled_test_forbidden')
            candidates = json.loads((stage / 'candidates.json').read_text(encoding='utf-8'))
            candidates['blocks'][0]['original_text'] = '1 Forged but internally rehashed text.'
            save(stage / 'candidates.json', candidates)
            manifest = json.loads(original_manifest)
            for artifact in manifest['outputs']:
                artifact['sha256'] = digest((stage / artifact['path']).read_bytes())
            unsigned = {k: v for k, v in manifest.items() if k != 'manifest_sha256'}
            manifest['manifest_sha256'] = digest((json.dumps(unsigned, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8'))
            save(stage / 'stage-manifest.json', manifest)
            result = self.invoke('source_revision.py', 'validate', {'schema_version': '1.0',
                'stage_manifest_path': str(stage / 'stage-manifest.json'), 'allow_controlled_test': True}, root, expected=4)
            self.assertEqual(result['code'], 'revision_recomputation_mismatch')

    def test_confirmed_missing_clause_cannot_be_inserted_into_another_gap(self) -> None:
        with tempfile.TemporaryDirectory(prefix='esa-revision-gap-') as directory:
            root = Path(directory)
            request, packet, original = self.prepare(root)
            correction = packet['corrections'][0]
            question = json.loads(Path(correction['confirmation']['question_path']).read_text(encoding='utf-8'))
            block_id = original['blocks'][0]['block_id']
            question.update(clause_id='1.1', image_transcription_draft='1.1 Missing clause.',
                            before_block_id=block_id, after_block_id=None, insert_order=1)
            question['options'][0]['proposed_decision'] = {'source_coverage_omission_confirmed': True}
            correction.update(operation='insert', clause_id='1.1', original_blocks=[],
                              replacement_text='1.1 Missing clause.', before_block_id=None,
                              after_block_id=block_id, insert_order=1)
            self.refresh_confirmation(correction, question)
            save(Path(request['corrections_path']), packet)
            result = self.invoke('source_revision.py', 'import', request, root, expected=3)
            self.assertEqual(result['code'], 'revision_confirmation_scope')

    def test_actual_mode_rejects_an_image_not_bound_to_the_registered_page(self) -> None:
        # Deliberately simulated metadata in a disposable negative fixture, never real human evidence.
        with tempfile.TemporaryDirectory(prefix='esa-revision-unbound-image-') as directory:
            root = Path(directory)
            request, packet, _ = self.prepare(root, input_kind='user_provided')
            correction = packet['corrections'][0]
            question = json.loads(Path(correction['confirmation']['question_path']).read_text(encoding='utf-8'))
            self.refresh_confirmation(correction, question, response_updates={
                'human_confirmed': True, 'test_only': False, 'recorded_at_utc': '2026-01-01T00:00:00Z'})
            packet['test_only'] = False
            request['allow_controlled_test'] = False
            save(Path(request['corrections_path']), packet)
            result = self.invoke('source_revision.py', 'import', request, root, expected=3)
            self.assertEqual(result['code'], 'revision_confirmation_scope')

    def test_fifteen_page_batch_preserves_six_corrections_and_reconstructs_two_blocks(self) -> None:
        with tempfile.TemporaryDirectory(prefix='esa-revision-batch-') as directory:
            root = Path(directory)
            manifest, base, _ = sampling_fixture.SamplingCliTests().prepare_reviewed_source(root, 15)
            review_helper = sampling_fixture.review_fixture.SourceReviewCliTests()
            base = review_helper.controlled_candidate_stage(base, 'batch-base',
                ['1 Scope\nOriginal continuation.'], split_first_block=True)
            original = json.loads((base.parent / 'candidates.json').read_text(encoding='utf-8'))
            inventory_path = base.parent / 'inventory.json'
            inventory = json.loads(inventory_path.read_text(encoding='utf-8'))
            for item in inventory['domains']['pages']['items']:
                if item['source'].get('pdf_page') == 1:
                    item['source']['block_ids'] = original['pages'][0]['block_ids']
            save(inventory_path, inventory)
            review_helper.rewrite_stage_outputs(base)
            originals = {b['block_id']: b for b in original['blocks']}
            image = root / 'synthetic-page.png'
            image.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII='))
            corrections = []
            expected_texts = ['1 Reconstructed complete clause.', '2 Corrected inert gas.',
                              '3 Temperature is 5 ℃ to 40 ℃.', '4 Corrected pressure is 2 MPa.',
                              '5.1 Missing liquid pressure is 1.5 MPa.', '5.2 Missing gas pressure is 1.1 MPa.']
            for index, text in enumerate(expected_texts):
                page_number = min(index + 1, 5)
                page = original['pages'][page_number - 1]
                clause = text.split(' ', 1)[0]
                inserting = index >= 4
                old_ids = [] if inserting else page['block_ids']
                decision = {'source_coverage_omission_confirmed' if inserting else 'source_partial_omission_confirmed': True}
                question = {'question_id': f'SYNTHETIC-BATCH-{index}', 'test_only': True,
                    'source_sha256': original['source']['sha256'], 'standard_id': original['standard_id'],
                    'edition': original['edition'], 'pdf_page': page_number, 'clause_id': clause,
                    'base_stage_manifest_sha256': digest(base.read_bytes()), 'image_transcription_draft': text,
                    'raw_retained_text': '\n'.join(originals[b]['original_text'] for b in old_ids),
                    'image_path': str(image), 'image_sha256': digest(image.read_bytes()),
                    'options': [{'choice': '1', 'proposed_decision': decision}], 'actual_user_reply': None}
                question_path = root / f'synthetic-question-{index}.json'
                response_path = root / f'synthetic-response-{index}.json'
                correction = {'correction_id': f'batch-{index}', 'operation': 'insert' if inserting else 'replace',
                    'clause_id': clause, 'pdf_page': page_number,
                    'original_blocks': [{'block_id': b, 'text_sha256': digest(originals[b]['original_text'].encode('utf-8'))} for b in old_ids],
                    'replacement_text': text, 'confirmation': {'question_path': str(question_path),
                        'response_path': str(response_path)}}
                if inserting:
                    gap = dict(before_block_id=page['block_ids'][-1], after_block_id=None, insert_order=index - 3)
                    question.update(gap)
                    correction.update(gap)
                save(question_path, question)
                save(response_path, {'question_id': question['question_id'], 'question_sha256': digest(question_path.read_bytes()),
                    'actual_user_reply': '1', 'accepted_decision': decision, 'human_confirmed': False,
                    'test_only': True, 'reviewer_id': 'synthetic-batch-fixture'})
                correction['confirmation'].update(question_sha256=digest(question_path.read_bytes()), response_sha256=digest(response_path.read_bytes()))
                corrections.append(correction)
            packet_path = root / 'batch-corrections.json'
            save(packet_path, {'schema_version': '1.0', 'source_sha256': original['source']['sha256'],
                'base_stage_manifest_sha256': digest(base.read_bytes()), 'test_only': True, 'corrections': corrections})
            before = {p: digest(p.read_bytes()) for p in base.parent.rglob('*') if p.is_file()}
            request = {'schema_version': '1.0', 'manifest_path': str(manifest), 'stage_id': 'batch-revision',
                'base_stage_manifest_path': str(base), 'corrections_path': str(packet_path), 'allow_controlled_test': True}
            self.invoke('source_revision.py', 'import', request, root)
            stage = base.parent.parent / request['stage_id']
            self.invoke('source_revision.py', 'validate', {'schema_version': '1.0',
                'stage_manifest_path': str(stage / 'stage-manifest.json'), 'allow_controlled_test': True}, root)
            revised = json.loads((stage / 'candidates.json').read_text(encoding='utf-8'))
            report = json.loads((stage / 'revision-report.json').read_text(encoding='utf-8'))
            self.assertEqual([p['pdf_page'] for p in revised['pages']], list(range(1, 16)))
            new_by_id = {b['block_id']: b for b in revised['blocks']}
            self.assertEqual([new_by_id[c['new_block_id']]['original_text'] for c in report['corrections']], expected_texts)
            self.assertEqual(len(report['corrections'][0]['old_block_ids']), 2)
            self.assertEqual(len(revised['blocks']), 17)
            consumed = {b['block_id'] for c in corrections for b in c['original_blocks']}
            for block_id, block in originals.items():
                if block_id not in consumed:
                    self.assertEqual(new_by_id[block_id], block)
                else:
                    self.assertNotIn(block_id, new_by_id)
            for path, expected_hash in before.items():
                self.assertEqual(digest(path.read_bytes()), expected_hash)
            self.assertFalse(revised['source_complete'])
            self.assertEqual(revised['review_status'], 'unreviewed')


if __name__ == '__main__':
    unittest.main()
