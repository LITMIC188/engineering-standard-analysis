"""Public review/advance flows for explicitly attributed agent page evidence."""
from __future__ import annotations
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from tests import test_source_advance_cli as advance_fixture
from tests import test_source_review_cli as review_fixture
from tests import test_source_revision_cli as revision_fixture
from tests.test_source_revision_cli import save

def read(path):
    return json.loads(path.read_text(encoding='utf-8'))

def digest(data):
    return hashlib.sha256(data).hexdigest()

def sha(path):
    return digest(path.read_bytes())

def canonical(value):
    return (json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',', ':'))+'\n').encode('utf-8')

class SourcePageReviewCliTests(unittest.TestCase):
    def prepare(self, root, *, empty_page=False, page_status="low_confidence", page_warnings=None):
        manifest, original, _, _ = advance_fixture.SourceAdvanceCliTests().prepare_pipeline(root, second_page=True)
        fixture=review_fixture.SourceReviewCliTests()
        stage=fixture.controlled_candidate_stage(original,'page-evidence-base',
            ['1 Scope\nOrdinary descriptive source text.','2 Requirements\nSecond page remains unreviewed.'],split_first_block=True)
        candidate=read(stage.parent/'candidates.json')
        if empty_page:
            candidate['blocks']=[b for b in candidate['blocks'] if b['source']['pdf_page']!=1]
            candidate['pages'][0]['block_ids']=[]
        from PIL import Image
        record=read(stage)
        for page in candidate['pages']:
            image_name=f"pages/page-{page['pdf_page']:04}.png"
            image=stage.parent/image_name;image.parent.mkdir(exist_ok=True)
            Image.new('RGB',(8,8),'white').save(image)
            page.update(image_path=image_name,image_sha256=sha(image),text_status=page_status if page['pdf_page']==1 else 'low_confidence',warnings=page_warnings if page['pdf_page']==1 and page_warnings is not None else ['below_minimum_confidence'])
            record['outputs'].append({'path':image_name,'sha256':sha(image)})
        save(stage.parent/'candidates.json',candidate);save(stage,record);fixture.rewrite_stage_outputs(stage)
        expected=fixture.make_inventory(candidate['source']['sha256'],candidate,omit_annex=True,explicit_empty=True)
        observed=read(stage.parent/'inventory.json')
        expected['domains']['chapters']=deepcopy(observed['domains']['chapters'])
        expected['domains']['chapters']['status']='candidate'
        save(root/'page-expected.json',expected)
        first=[b for b in candidate['blocks'] if b['source']['pdf_page']==1]
        engineering=(first or candidate['blocks'])[0]['block_id']
        save(root/'page-risks.json',{'schema_version':'1.0','source_sha256':candidate['source']['sha256'],'blocks':[
            {'block_id':b['block_id'],'risk_tier':'engineering' if b['block_id']==engineering else 'ordinary','rationale':'Explicit synthetic route.'} for b in candidate['blocks']]})
        request={'schema_version':'1.0','manifest_path':str(manifest),'stage_id':'page-review-base','candidate_stage_manifest_path':str(stage),'expected_inventory_path':str(root/'page-expected.json'),'risk_map_path':str(root/'page-risks.json')}
        self.invoke('source_review.py',None,request,root)
        cards=read(stage.parent.parent/'page-review-base/cards.json')['cards']
        card=next(c for c in cards if c['category']=='page_evidence_unavailable' and c['source_locations'][0]['pdf_page']==1)
        page=candidate['pages'][0]
        evidence={k:candidate[k] for k in ['job_id','input_identity','standard_id','edition']}
        evidence.update(schema_version='1.0',source_sha256=candidate['source']['sha256'],candidate_stage_manifest_sha256=sha(stage),
            reviewer={'kind':'agent','id':'synthetic-agent'},test_only=True,human_reviewed=False,professional_signoff=False,
            pages=[{'pdf_page':1,'image_path':str(stage.parent/page['image_path']),'image_sha256':page['image_sha256'],
                'card_id':card['card_id'],'card_sha256':digest(canonical(card)),
                'page_observation':'Synthetic complete-page visual record; not actual source review.',
                'blocks':[{'block_id':b['block_id'],'text_sha256':digest(b['original_text'].encode('utf-8')),
                    'disposition':'matched','note':'Synthetic comparison of this exact block.'} for b in first]}])
        save(root/'agent-page-review.json',evidence)
        request.update(stage_id='page-review-agent',page_review_path=str(root/'agent-page-review.json'),page_review_sha256=sha(root/'agent-page-review.json'),page_review_reviewer_id='synthetic-agent')
        return request,evidence,candidate,engineering

    def invoke(self,script,operation,request,root,expected=0):
        return revision_fixture.SourceRevisionCliTests().invoke(script,operation,request,root,expected=expected)

    def test_agent_evidence_resolves_only_reviewed_page_and_keeps_engineering_route(self):
        with tempfile.TemporaryDirectory(prefix='esa-page-') as d:
            root=Path(d);request,evidence,candidate,engineering=self.prepare(root)
            stage=Path(request['candidate_stage_manifest_path']).parent
            original=(stage/'candidates.json').read_bytes()
            self.invoke('source_review.py',None,request,root)
            review=stage.parent/request['stage_id']
            cards=read(review/'cards.json')['cards']
            self.assertTrue(any(c['status']=='notice' and c['category']=='agent_page_review_notice' for c in cards))
            self.assertTrue(any(c['status']=='open' and c['source_locations'][0]['pdf_page']==2 for c in cards if c['source_locations']))
            self.assertEqual(read(review/'page-review-report.json')['resolved_pages'],[1])
            advance={'schema_version':'1.0','manifest_path':request['manifest_path'],'stage_id':'page-advance-agent',
                'candidate_stage_manifest_path':request['candidate_stage_manifest_path'],
                'review_stage_manifest_path':str(review/'stage-manifest.json'),'allow_controlled_test':True}
            self.invoke('source_advance.py','advance',advance,root)
            destination=stage.parent/advance['stage_id'];snapshot=read(destination/'machine-snapshot.json');draft=read(destination/'draft-input.json')
            expected={b['block_id'] for b in candidate['blocks'] if b['source']['pdf_page']==1 and b['block_id']!=engineering}
            self.assertEqual(set(draft['ready_for_draft']),expected)
            self.assertTrue(any(x['block_id']==engineering and x['code']=='risk_not_ordinary' for x in snapshot['block_reasons']))
            self.assertFalse(draft['source_complete']);self.assertEqual(draft['human_review_status'],'unreviewed')
            self.assertEqual(original,(stage/'candidates.json').read_bytes())
            self.invoke('source_advance.py','validate',{'schema_version':'1.0','manifest_path':request['manifest_path'],'stage_manifest_path':str(destination/'stage-manifest.json')},root)

    def test_mismatched_page_evidence_is_rejected_before_stage_commit(self):
        cases=['source','candidate','reviewer','human','test','page','image','card','card_hash','text',
               'missing_block','duplicate_block','matched_edit','unknown_field','evidence_hash']
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory(prefix='esa-page-reject-') as d:
                root=Path(d);request,evidence,_,_=self.prepare(root)
                page=evidence['pages'][0]
                if case=='source':evidence['source_sha256']='0'*64
                elif case=='candidate':evidence['candidate_stage_manifest_sha256']='0'*64
                elif case=='reviewer':evidence['reviewer']['id']='unbound-agent'
                elif case=='human':evidence['human_reviewed']=True
                elif case=='test':evidence['test_only']=False
                elif case=='page':page['pdf_page']=2
                elif case=='image':page['image_sha256']='0'*64
                elif case=='card':page['card_id']='C-'+'0'*20
                elif case=='card_hash':page['card_sha256']='0'*64
                elif case=='text':page['blocks'][0]['text_sha256']='0'*64
                elif case=='missing_block':page['blocks'].pop()
                elif case=='duplicate_block':page['blocks'].append(deepcopy(page['blocks'][0]))
                elif case=='matched_edit':page['blocks'][0]['display_text']='Changed numeric requirement.'
                elif case=='unknown_field':evidence['source_complete']=True
                save(Path(request['page_review_path']),evidence)
                request['page_review_sha256']=sha(Path(request['page_review_path'])) if case!='evidence_hash' else '0'*64
                self.invoke('source_review.py',None,request,root,expected=3)
                self.assertFalse((Path(request['candidate_stage_manifest_path']).parent.parent/request['stage_id']).exists())

    def test_unresolved_or_editorial_blocks_do_not_become_ready_source(self):
        for disposition in ['unresolved','layout_only','nontext']:
            with self.subTest(disposition=disposition), tempfile.TemporaryDirectory(prefix='esa-page-pending-') as d:
                root=Path(d);request,evidence,candidate,engineering=self.prepare(root)
                ordinary=next(x for x in evidence['pages'][0]['blocks'] if x['block_id']!=engineering)
                ordinary['disposition']=disposition
                if disposition=='layout_only':ordinary['display_text']='Separate layout overlay.'
                save(Path(request['page_review_path']),evidence);request['page_review_sha256']=sha(Path(request['page_review_path']))
                self.invoke('source_review.py',None,request,root)
                stages=Path(request['candidate_stage_manifest_path']).parent.parent
                report=read(stages/request['stage_id']/'page-review-report.json')
                self.assertEqual(report['resolved_pages'],[] if disposition=='unresolved' else [1])
                advance={'schema_version':'1.0','manifest_path':request['manifest_path'],'stage_id':'pending-advance',
                    'candidate_stage_manifest_path':request['candidate_stage_manifest_path'],
                    'review_stage_manifest_path':str(stages/request['stage_id']/'stage-manifest.json'),'allow_controlled_test':True}
                self.invoke('source_advance.py','advance',advance,root,expected=2)
                draft=read(stages/'pending-advance/draft-input.json')
                self.assertEqual(draft['ready_for_draft'],[]);self.assertFalse(draft['source_complete'])
                snapshot=read(stages/'pending-advance/machine-snapshot.json')
                self.assertTrue(any(x['block_id']==ordinary['block_id'] and x['code']=='agent_editorial_overlay_pending' for x in snapshot['block_reasons']))

    def test_downstream_rejects_changed_agent_record(self):
        with tempfile.TemporaryDirectory(prefix='esa-page-drift-') as d:
            root=Path(d);request,evidence,_,_=self.prepare(root)
            self.invoke('source_review.py',None,request,root)
            stages=Path(request['candidate_stage_manifest_path']).parent.parent
            advance={'schema_version':'1.0','manifest_path':request['manifest_path'],'stage_id':'drift-advance',
                'candidate_stage_manifest_path':request['candidate_stage_manifest_path'],
                'review_stage_manifest_path':str(stages/request['stage_id']/'stage-manifest.json'),'allow_controlled_test':True}
            self.invoke('source_advance.py','advance',advance,root)
            evidence['reviewer']['id']='changed-agent';save(Path(request['page_review_path']),evidence)
            self.invoke('source_advance.py','validate',{'schema_version':'1.0','manifest_path':request['manifest_path'],
                'stage_manifest_path':str(stages/'drift-advance/stage-manifest.json')},root,expected=4)

    def test_zero_block_low_confidence_page_cannot_be_resolved(self):
        with tempfile.TemporaryDirectory(prefix='esa-page-empty-') as d:
            root=Path(d);request,_,_,_=self.prepare(root,empty_page=True)
            self.invoke('source_review.py',None,request,root,expected=3)
            self.assertFalse((Path(request['candidate_stage_manifest_path']).parent.parent/request['stage_id']).exists())

    def test_agent_evidence_cannot_clear_failed_empty_or_additional_warning_pages(self):
        for status,warnings in [('empty',['below_minimum_confidence']),('failed',['below_minimum_confidence']),
                                ('low_confidence',['below_minimum_confidence','image_region_present_unread'])]:
            with self.subTest(status=status,warnings=warnings), tempfile.TemporaryDirectory(prefix='esa-page-warning-') as d:
                root=Path(d);request,_,_,_=self.prepare(root,page_status=status,page_warnings=warnings)
                self.invoke('source_review.py',None,request,root,expected=3)
                self.assertFalse((Path(request['candidate_stage_manifest_path']).parent.parent/request['stage_id']).exists())

if __name__=='__main__':unittest.main()
