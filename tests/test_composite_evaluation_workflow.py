"""Public composite evaluation import -> semantic review -> candidate export behavior."""
from __future__ import annotations
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from tests.evaluation_fixtures import prepare_evaluation_articles, canonical_json, _trace
ROOT=Path(__file__).resolve().parents[1]

class CompositeEvaluationWorkflowTests(unittest.TestCase):
    def run_cli(self, script: str, operation: str, request: dict, folder: Path) -> dict:
        path=folder/(script+'-'+operation+'-'+request.get('stage_id','check')+'.json')
        path.write_bytes(canonical_json(request))
        result=subprocess.run([sys.executable,'-X','utf8',str(ROOT/'scripts'/script),operation,'--request',str(path)],cwd=ROOT,capture_output=True,text=True,encoding='utf-8')
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        return json.loads(result.stdout)

    def test_distinct_source_blocks_keep_their_order_and_translation_changes_keep_source_identity(self):
        with tempfile.TemporaryDirectory(prefix='eu-cross-') as tmp:
            root=Path(tmp);fixture=prepare_evaluation_articles(root,build_downstream=False,second_page=True)
            candidate=json.loads((fixture['candidate_stage_manifest_path'].parent/'candidates.json').read_text(encoding='utf-8'))
            blocks=sorted(candidate['blocks'],key=lambda b:(b['source']['pdf_page'],b['read_order']))
            self.assertEqual(len(blocks),2)
            spans=[{'block_id':b['block_id'],'start':0,'end':len(b['original_text']),'quote':b['original_text']} for b in blocks]
            unit={'anchor_block_id':blocks[0]['block_id'],'source_spans':spans,'display_text':'1 Scope. 2 Requirements.','correction_note':'Synthetic explicit transcription draft; raw page texts retained.','translation':'1 范围。2 要求。','scoped_confirmations':[]}
            sys.path.insert(0,str(ROOT/'scripts'))
            from evaluation_units import load_evaluation_units_stage
            loaded=[]
            for i,translation in enumerate(['1 范围。2 要求。','1 适用范围。2 技术要求。']):
                units_path=root/f'units-{i}.json';units_path.write_bytes(canonical_json({'schema_version':'1.0','units':[{**unit,'translation':translation}]}))
                sid=f'cross-unit-{i}'
                self.run_cli('evaluation_units.py','import',{'schema_version':'1.0','manifest_path':str(fixture['manifest']),'stage_id':sid,'candidate_stage_manifest_path':str(fixture['candidate_stage_manifest_path']),'source_advance_manifest_path':str(fixture['source_advance_stage_manifest_path']),'requirements_stage_manifest_path':str(fixture['requirements_stage_manifest_path']),'units_path':str(units_path),'allow_controlled_test':True},root)
                loaded.append(load_evaluation_units_stage(fixture['manifest'].parent/f'workflow-stages/{sid}/stage-manifest.json',allow_controlled_test=True,allow_evaluation_only=True)['units'][0])
            self.assertEqual(loaded[0]['source_spans'],spans)
            self.assertEqual(loaded[0]['unit_id'],loaded[1]['unit_id'])
            self.assertNotEqual(loaded[0]['translation_hash'],loaded[1]['translation_hash'])

    def test_composite_unit_enters_semantic_and_candidate_workflow_without_inheriting_human_answers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);fixture=prepare_evaluation_articles(root,build_downstream=False)
            b=fixture['block'];text=b['original_text'];cut=text.index(' ')
            units_path=root/'composite-units.json'
            units_path.write_bytes(canonical_json({'schema_version':'1.0','units':[{'anchor_block_id':b['block_id'],'source_spans':[{'block_id':b['block_id'],'start':0,'end':cut,'quote':text[:cut]},{'block_id':b['block_id'],'start':cut,'end':len(text),'quote':text[cut:]}],'display_text':text,'correction_note':'Synthetic exact-slice concatenation; no content corrections.','translation':'1 范围。这是完整的合成来源页。','scoped_confirmations':[]}]}))
            self.run_cli('evaluation_units.py','import',{'schema_version':'1.0','manifest_path':str(fixture['manifest']),'stage_id':'composite-units','candidate_stage_manifest_path':str(fixture['candidate_stage_manifest_path']),'source_advance_manifest_path':str(fixture['source_advance_stage_manifest_path']),'requirements_stage_manifest_path':str(fixture['requirements_stage_manifest_path']),'units_path':str(units_path),'allow_controlled_test':True},root)
            units_stage=fixture['manifest'].parent/'workflow-stages/composite-units/stage-manifest.json'
            sys.path.insert(0,str(ROOT/'scripts'))
            from evaluation_units import load_evaluation_units_stage
            unit=load_evaluation_units_stage(units_stage,allow_controlled_test=True,allow_evaluation_only=True)['blocks'][0]
            self.assertTrue(unit['block_id'].startswith('EU-'))
            from draft_articles import load_articles_stage
            from workflow_contract import WorkflowError
            with self.assertRaises(WorkflowError) as rejected:
                load_articles_stage(units_stage,allow_controlled_test=True)
            self.assertEqual(rejected.exception.code,'evaluation_only_rejected')
            self.run_cli('semantic_review.py','export',{'schema_version':'1.0','manifest_path':str(fixture['manifest']),'stage_id':'composite-semantic-export','articles_stage_manifest_path':str(units_stage),'block_ids':[unit['block_id']],'context_block_ids':[],'task_id':'composite-semantic','expected_producer':{'model':'fixture-model','effort':'medium','role':'reviewer'},'allow_controlled_test':True},root)
            semdir=fixture['manifest'].parent/'workflow-stages/composite-semantic-export'
            task=json.loads((semdir/'task.json').read_text(encoding='utf-8'))
            self.assertEqual(task['blocks'][0]['original_text'],text)
            self.assertFalse(task['human_reviewed'])
            result=_trace(root,task,{'blocks':[{'block_id':unit['block_id'],'status':'checked','findings':[]}]},'composite-semantic')
            rp=root/'semantic-result.json';rp.write_bytes(canonical_json(result))
            self.run_cli('semantic_review.py','import',{'schema_version':'1.0','manifest_path':str(fixture['manifest']),'stage_id':'composite-semantic-import','task_stage_manifest_path':str(semdir/'stage-manifest.json'),'result_path':str(rp),'attempt_id':'composite-semantic-attempt','allow_controlled_test':True},root)
            sem=fixture['manifest'].parent/'workflow-stages/composite-semantic-import/stage-manifest.json'
            self.run_cli('goldset.py','export',{'schema_version':'1.0','manifest_path':str(fixture['manifest']),'stage_id':'composite-goldset','requirements_stage_manifest_path':str(fixture['requirements_stage_manifest_path']),'semantic_stage_manifest_path':str(sem),'candidate_scan_policy':'ocr_risk_v2','allow_controlled_test':True},root)
            out=fixture['manifest'].parent/'workflow-stages/composite-goldset'
            samples=json.loads((out/'samples.json').read_text(encoding='utf-8'))
            self.assertTrue(samples['evaluation_only'])
            self.assertFalse(samples['pass_eligible'])
            self.assertEqual({s['block_id'] for s in samples['samples']},{unit['block_id']})
            self.assertTrue(any(s['category']=='safety' for s in samples['samples']))
            answers=json.loads((out/'annotation-task.json').read_text(encoding='utf-8'))
            self.assertNotIn('answers',answers)
            from goldset import load_goldset_stage
            self.assertEqual(load_goldset_stage(out/'stage-manifest.json',allow_controlled_test=True)['samples'],samples)

if __name__=='__main__':unittest.main()
