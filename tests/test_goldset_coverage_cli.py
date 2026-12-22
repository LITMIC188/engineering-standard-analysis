"""Public versioned candidate coverage without invalidating historical stages."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests.evaluation_fixtures import canonical_json, prepare_evaluation_articles, _trace

ROOT = Path(__file__).resolve().parents[1]


class GoldsetCoverageCliTests(unittest.TestCase):
    def invoke(self, script: str, operation: str, request: dict, folder: Path, *, timeout: float | None = None) -> dict:
        path = folder / (request['stage_id'] + '-request.json')
        path.write_bytes(canonical_json(request))
        result = subprocess.run([sys.executable, '-X', 'utf8', str(ROOT / 'scripts' / script),
            operation, '--request', str(path)], cwd=ROOT, capture_output=True, text=True, encoding='utf-8', timeout=timeout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def prepare(self, root: Path, text: str = 'If a switch requires 5 N and 10 A, it shall not move.') -> tuple[dict, Path]:
        fixture = prepare_evaluation_articles(root, build_downstream=False)
        block = fixture['block']
        raw = block['original_text']
        cut = len(raw) // 2
        unit_input = root / 'units.json'
        unit_input.write_bytes(canonical_json({'schema_version': '1.0', 'units': [{
            'anchor_block_id': block['block_id'], 'source_spans': [
                {'block_id': block['block_id'], 'start': 0, 'end': cut, 'quote': raw[:cut]},
                {'block_id': block['block_id'], 'start': cut, 'end': len(raw), 'quote': raw[cut:]}],
            'display_text': text, 'translation': '如果开关需要5 N和10 A，则其不应移动。',
            'correction_note': 'Explicit synthetic evaluation draft; no actual standard or human approval.',
            'scoped_confirmations': []}]}))
        self.invoke('evaluation_units.py', 'import', {'schema_version': '1.0',
            'manifest_path': str(fixture['manifest']), 'stage_id': 'coverage-units',
            'candidate_stage_manifest_path': str(fixture['candidate_stage_manifest_path']),
            'source_advance_manifest_path': str(fixture['source_advance_stage_manifest_path']),
            'requirements_stage_manifest_path': str(fixture['requirements_stage_manifest_path']),
            'units_path': str(unit_input), 'allow_controlled_test': True}, root)
        stages = fixture['manifest'].parent / 'workflow-stages'
        unit = json.loads((stages / 'coverage-units/units.json').read_text(encoding='utf-8'))['units'][0]
        self.invoke('semantic_review.py', 'export', {'schema_version': '1.0',
            'manifest_path': str(fixture['manifest']), 'stage_id': 'coverage-semantic-task',
            'articles_stage_manifest_path': str(stages / 'coverage-units/stage-manifest.json'),
            'block_ids': [unit['unit_id']], 'context_block_ids': [], 'task_id': 'coverage-semantic-task',
            'expected_producer': {'model': 'fixture-model', 'effort': 'medium', 'role': 'reviewer'},
            'allow_controlled_test': True}, root)
        task = json.loads((stages / 'coverage-semantic-task/task.json').read_text(encoding='utf-8'))
        result_path = root / 'semantic-result.json'
        result_path.write_bytes(canonical_json(_trace(root, task,
            {'blocks': [{'block_id': unit['unit_id'], 'status': 'checked', 'findings': []}]}, 'coverage')))
        self.invoke('semantic_review.py', 'import', {'schema_version': '1.0',
            'manifest_path': str(fixture['manifest']), 'stage_id': 'coverage-semantic-import',
            'task_stage_manifest_path': str(stages / 'coverage-semantic-task/stage-manifest.json'),
            'result_path': str(result_path), 'attempt_id': 'coverage-semantic-attempt',
            'allow_controlled_test': True}, root)
        request = {'schema_version': '1.0', 'manifest_path': str(fixture['manifest']),
            'requirements_stage_manifest_path': str(fixture['requirements_stage_manifest_path']),
            'semantic_stage_manifest_path': str(stages / 'coverage-semantic-import/stage-manifest.json'),
            'allow_controlled_test': True}
        return request, stages

    def test_explicit_coverage_policy_finds_if_and_newtons_without_article_a(self) -> None:
        sys.path.insert(0, str(ROOT / 'scripts'))
        from goldset import load_goldset_stage
        with tempfile.TemporaryDirectory(prefix='esa-cov-') as directory:
            root = Path(directory)
            request, stages = self.prepare(root)
            self.invoke('goldset.py', 'export', {**request, 'stage_id': 'coverage-old',
                'candidate_scan_policy': 'ocr_risk_v2'}, root)
            old_path = stages / 'coverage-old/samples.json'
            old_bytes = old_path.read_bytes()
            old = json.loads(old_bytes)
            quotes = lambda doc, category: [s['source_span']['quote'] for s in doc['samples'] if s['category'] == category]
            self.assertEqual(quotes(old, 'unit'), ['a', 'A'])
            self.assertEqual(quotes(old, 'condition'), [])

            self.invoke('goldset.py', 'export', {**request, 'stage_id': 'coverage-new',
                'candidate_scan_policy': 'coverage_v3'}, root)
            new = load_goldset_stage(stages / 'coverage-new/stage-manifest.json', allow_controlled_test=True)['samples']
            self.assertEqual(quotes(new, 'unit'), ['N', 'A'])
            self.assertEqual(quotes(new, 'condition'), ['If'])
            self.assertEqual(quotes(new, 'number'), ['5', '10'])
            self.assertEqual(quotes(new, 'negation'), ['not'])
            self.assertEqual(len(quotes(new, 'safety')), 1)
            self.assertEqual(new['candidate_scan_policy'], 'coverage_v3')
            self.assertTrue(new['evaluation_only'])
            self.assertFalse(new['human_reviewed'])
            self.assertFalse(new['pass_eligible'])
            self.assertNotEqual(hashlib.sha256(canonical_json(new)).hexdigest(), hashlib.sha256(old_bytes).hexdigest())
            self.assertEqual(old_path.read_bytes(), old_bytes)
            self.assertEqual(load_goldset_stage(stages / 'coverage-old/stage-manifest.json', allow_controlled_test=True)['samples'], old)
            self.assertNotIn('answers', json.loads((stages / 'coverage-new/annotation-task.json').read_text(encoding='utf-8')))

    def test_policy_survives_test_freeze_blind_evaluation_and_historical_reload(self) -> None:
        sys.path.insert(0, str(ROOT / 'scripts'))
        from goldset import load_goldset_stage
        for policy in ('coverage_v3', 'coverage_v4', 'coverage_v5', 'coverage_v6'):
            with self.subTest(policy=policy):
                with tempfile.TemporaryDirectory(prefix='esa-cov-freeze-') as directory:
                    root = Path(directory)
                    request, stages = self.prepare(root)
                    self.invoke('goldset.py', 'export', {**request, 'stage_id': 'coverage-export',
                        'candidate_scan_policy': policy}, root)
                    export = stages / 'coverage-export'
                    samples = json.loads((export / 'samples.json').read_text(encoding='utf-8'))
                    annotations = root / 'annotations.json'
                    annotations.write_bytes(canonical_json({'schema_version': '1.0',
                        'samples_sha256': hashlib.sha256(canonical_json(samples)).hexdigest(),
                        'test_only': True, 'human_confirmed': False,
                        'answers': [{'sample_id': s['sample_id'], 'uncertain': False, 'expected_findings': []}
                            for s in samples['samples']]}))
                    self.invoke('goldset.py', 'freeze', {'schema_version': '1.0',
                        'manifest_path': request['manifest_path'], 'stage_id': 'coverage-freeze',
                        'export_stage_manifest_path': str(export / 'stage-manifest.json'),
                        'annotations_path': str(annotations), 'test_only': True, 'task_id': 'coverage-blind',
                        'expected_producer': {'model': 'fixture-model', 'effort': 'medium', 'role': 'reviewer'},
                        'allow_controlled_test': True}, root)
                    frozen = load_goldset_stage(stages / 'coverage-freeze/stage-manifest.json', allow_controlled_test=True)
                    blind = frozen['blind-input.json']
                    self.assertEqual(blind['candidate_scan_policy'], policy)
                    self.assertEqual(frozen['goldset-manifest.json']['candidate_scan_policy'], policy)
                    for forbidden in ['expected_findings', 'annotations_path', 'answers_sha256']:
                        self.assertNotIn(forbidden, json.dumps(blind))
                    result_path = root / 'blind-result.json'
                    result_path.write_bytes(canonical_json(_trace(root, blind,
                        {'samples': [{'sample_id': s['sample_id'], 'findings': []} for s in blind['samples']]}, 'coverage-blind')))
                    self.invoke('goldset.py', 'evaluate', {'schema_version': '1.0',
                        'manifest_path': request['manifest_path'], 'stage_id': 'coverage-evaluate',
                        'freeze_stage_manifest_path': str(stages / 'coverage-freeze/stage-manifest.json'),
                        'result_path': str(result_path), 'allow_controlled_test': True}, root)
                    report = load_goldset_stage(stages / 'coverage-evaluate/stage-manifest.json', allow_controlled_test=True)['report']
                    self.assertEqual(report['candidate_scan_policy'], policy)
                    self.assertTrue(report['evaluation_only'])
                    self.assertFalse(report['pass_eligible'])
                    for result in report['per_category'].values():
                        self.assertEqual(result['recall_status'], 'insufficient_evidence')

    def test_newton_symbol_can_touch_its_number_without_matching_lowercase_n(self) -> None:
        with tempfile.TemporaryDirectory(prefix='esa-cov-symbol-') as directory:
            root = Path(directory)
            request, stages = self.prepare(root, 'If a switch needs 5N, not n or a, use 10 A.')
            self.invoke('goldset.py', 'export', {**request, 'stage_id': 'coverage-symbol',
                'candidate_scan_policy': 'coverage_v3'}, root)
            samples = json.loads((stages / 'coverage-symbol/samples.json').read_text(encoding='utf-8'))['samples']
            self.assertEqual([s['source_span']['quote'] for s in samples if s['category'] == 'unit'], ['N', 'A'])
            self.assertEqual([s['source_span']['quote'] for s in samples if s['category'] == 'number'], ['5', '10'])

    def test_celsius_policy_exports_exact_glyph_spans_without_changing_old_policies(self) -> None:
        sys.path.insert(0, str(ROOT / 'scripts'))
        from goldset import load_goldset_stage
        text = '5℃ 40 ℃ 5°℃; If a switch needs 5N and 10 A, not n.'
        with tempfile.TemporaryDirectory(prefix='esa-celsius-') as directory:
            root = Path(directory)
            request, stages = self.prepare(root, text)
            old_exports = []
            for policy in (None, 'ocr_risk_v2', 'coverage_v3'):
                stage_id = 'celsius-' + (policy or 'default')
                policy_request = {} if policy is None else {'candidate_scan_policy': policy}
                self.invoke('goldset.py', 'export', {**request, **policy_request, 'stage_id': stage_id}, root)
                manifest = stages / stage_id / 'stage-manifest.json'
                old = load_goldset_stage(manifest, allow_controlled_test=True)['samples']
                self.assertEqual([s['source_span']['quote'] for s in old['samples'] if s['category'] == 'unit'],
                    ['N', 'A'] if policy == 'coverage_v3' else ['a', 'A'])
                old_exports.append((manifest, old, (manifest.parent / 'samples.json').read_bytes()))

            self.invoke('goldset.py', 'export', {**request, 'stage_id': 'celsius-v4',
                'candidate_scan_policy': 'coverage_v4'}, root)
            new = load_goldset_stage(stages / 'celsius-v4/stage-manifest.json', allow_controlled_test=True)['samples']
            units = [s['source_span'] for s in new['samples'] if s['category'] == 'unit']
            self.assertEqual(units[:3], [
                {'start': 1, 'end': 2, 'quote': '℃'},
                {'start': 6, 'end': 7, 'quote': '℃'},
                {'start': 10, 'end': 11, 'quote': '℃'},
            ])
            self.assertEqual([s['quote'] for s in units], ['℃', '℃', '℃', 'N', 'A'])
            self.assertEqual(new['candidate_scan_policy'], 'coverage_v4')
            self.assertEqual([s['source_span']['quote'] for s in new['samples'] if s['category'] == 'condition'], ['If'])
            self.assertEqual([s['source_span']['quote'] for s in new['samples'] if s['category'] == 'negation'], ['not'])
            for manifest, old, original_bytes in old_exports:
                self.assertEqual((manifest.parent / 'samples.json').read_bytes(), original_bytes)
                self.assertEqual(load_goldset_stage(manifest, allow_controlled_test=True)['samples'], old)

    def test_numeric_comparisons_add_exact_condition_spans_and_preserve_other_samples(self) -> None:
        text = '<DN80, ≤ PN40, >Class150, >= 7, <=20, ≥3.5. <tag> </tag> < note. <<4. If ready, act.'
        with tempfile.TemporaryDirectory(prefix='esa-cov-v6-') as directory:
            root = Path(directory)
            request, stages = self.prepare(root, text)
            old_file = stages / 'bounds-v5/samples.json'
            self.invoke('goldset.py', 'export', {**request, 'stage_id': 'bounds-v5',
                'candidate_scan_policy': 'coverage_v5'}, root)
            old_bytes = old_file.read_bytes()
            old = json.loads(old_bytes)['samples']
            self.invoke('goldset.py', 'export', {**request, 'stage_id': 'bounds-v6',
                'candidate_scan_policy': 'coverage_v6'}, root)
            new = json.loads((stages / 'bounds-v6/samples.json').read_bytes())['samples']
            old_ids = {sample['sample_id'] for sample in old}
            added = [sample for sample in new if sample['sample_id'] not in old_ids]
            self.assertEqual([(row['category'], row['source_span']) for row in added], [
                ('condition', {'start': 0, 'end': 1, 'quote': '<'}),
                ('condition', {'start': 7, 'end': 8, 'quote': '≤'}),
                ('condition', {'start': 15, 'end': 16, 'quote': '>'}),
                ('condition', {'start': 26, 'end': 28, 'quote': '>='}),
                ('condition', {'start': 32, 'end': 34, 'quote': '<='}),
                ('condition', {'start': 38, 'end': 39, 'quote': '≥'}),
            ])
            self.assertEqual([row for row in new if row['sample_id'] in old_ids], old)
            self.assertEqual(old_file.read_bytes(), old_bytes)

    def test_coverage_v5_exports_complete_chinese_conditions_and_nested_negation(self) -> None:
        text = '如入口标记显示高低压差，或操作件不适宜本机冷态运行时\n当设备的测试压力低于6单位时\n当实时压力超过限值时，停止。\n当设备已经启动，随后停止。\n例如适用时。'
        with tempfile.TemporaryDirectory(prefix='esa-cov-v5-') as directory:
            root = Path(directory)
            request, stages = self.prepare(root, text)
            self.invoke('goldset.py', 'export', {**request, 'stage_id': 'coverage-v5',
                'candidate_scan_policy': 'coverage_v5'}, root)
            samples = json.loads((stages / 'coverage-v5/samples.json').read_text(encoding='utf-8'))['samples']
            selected = [(s['category'], s['source_span']) for s in samples
                if s['category'] in ('condition', 'negation')]
            self.assertEqual(selected, [
                ('condition', {'start': 0, 'end': 26,
                    'quote': '如入口标记显示高低压差，或操作件不适宜本机冷态运行时'}),
                ('negation', {'start': 16, 'end': 19, 'quote': '不适宜'}),
                ('condition', {'start': 27, 'end': 41, 'quote': '当设备的测试压力低于6单位时'}),
                ('condition', {'start': 42, 'end': 52, 'quote': '当实时压力超过限值时'}),
            ])

    def test_coverage_v5_handles_normative_continuations_and_sentence_punctuation(self) -> None:
        long_expression = ('当设备启动后所有传感器均完成逐项校验并记录状态且现场负责人确认控制系统处于正常运行模式'
            '并且所有联锁信息均已检查完成且测试环境不存在影响判断的异常信号同时记录文件已保存到指定位置以便'
            '后续独立复核和追溯且本次操作范围与批准的工作票保持一致且相关人员均已知晓当前设备状态且旁路措施'
            '已经按程序撤除且复位后的参数仍与预期设定值相符且输入输出通道的状态都经过核对并无遗漏时')
        self.assertGreater(len(long_expression), 120)
        long_clause = long_expression + '，应继续执行。'
        text = ('当设备启动时应保持稳定。\n当实时压力超过限值时，停止。\n' + long_clause +
            '\n当设备异常!? 记录结束时，应保存。\n如设备异常！？继续运行时，应停止。\n如温度超标时，应停止操作。')
        with tempfile.TemporaryDirectory(prefix='esa-cov-v5-bounds-') as directory:
            root = Path(directory)
            request, stages = self.prepare(root, text)
            self.invoke('goldset.py', 'export', {**request, 'stage_id': 'coverage-v5-bounds',
                'candidate_scan_policy': 'coverage_v5'}, root)
            samples = json.loads((stages / 'coverage-v5-bounds/samples.json').read_text(encoding='utf-8'))['samples']
            conditions = [s['source_span']['quote'] for s in samples if s['category'] == 'condition']
            self.assertEqual(conditions, [
                '当设备启动时',
                '当实时压力超过限值时',
                long_expression,
                '如温度超标时',
            ])

    def test_coverage_v5_exports_large_incomplete_conditions_without_rescanning_suffixes(self) -> None:
        text = '如a' * 50_000 + '时x'
        with tempfile.TemporaryDirectory(prefix='esa-cov-v5-large-') as directory:
            root = Path(directory)
            request, stages = self.prepare(root, text)
            self.invoke('goldset.py', 'export', {**request, 'stage_id': 'coverage-v5-large',
                'candidate_scan_policy': 'coverage_v5'}, root, timeout=10)
            samples = json.loads((stages / 'coverage-v5-large/samples.json').read_text(encoding='utf-8'))['samples']
            self.assertEqual([s for s in samples if s['category'] == 'condition'], [])


if __name__ == '__main__':
    unittest.main()
