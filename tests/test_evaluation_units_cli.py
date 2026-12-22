from __future__ import annotations

import json
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests.evaluation_fixtures import canonical_json, prepare_evaluation_articles

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from workflow_contract import WorkflowError


class EvaluationUnitsCliTests(unittest.TestCase):
    def test_public_import_validate_and_default_rejection(self):
        with tempfile.TemporaryDirectory(prefix="eu-") as temp:
            root = Path(temp)
            fixture = prepare_evaluation_articles(root, build_downstream=False)
            text = fixture["block"]["original_text"]
            cut = max(1, len(text) // 2)
            unit_file = root / "units.json"
            unit_file.write_bytes(canonical_json({"schema_version":"1.0","units":[{
                "anchor_block_id":fixture["block"]["block_id"],
                "source_spans":[{"block_id":fixture["block"]["block_id"],"start":0,"end":cut,"quote":text[:cut]},
                    {"block_id":fixture["block"]["block_id"],"start":cut,"end":len(text),"quote":text[cut:]}],
                "display_text":"Explicit composite transcription draft","correction_note":"Synthetic fixture transcription",
                "translation":"合成复合译文","scoped_confirmations":[]}]}))
            request = {"schema_version":"1.0","manifest_path":str(fixture["manifest"]),"stage_id":"evaluation-units",
                "candidate_stage_manifest_path":str(fixture["candidate_stage_manifest_path"]),
                "source_advance_manifest_path":str(fixture["source_advance_stage_manifest_path"]),
                "requirements_stage_manifest_path":str(fixture["requirements_stage_manifest_path"]),
                "units_path":str(unit_file),"allow_controlled_test":True}
            request_path=root/"import.json"; request_path.write_bytes(canonical_json(request))
            imported = subprocess.run([sys.executable,"-X","utf8",str(ROOT/"scripts/evaluation_units.py"),"import","--request",str(request_path)],cwd=ROOT,capture_output=True,text=True)
            self.assertEqual(imported.returncode,0,imported.stdout+imported.stderr)
            stage = fixture["manifest"].parent/"workflow-stages/evaluation-units/stage-manifest.json"
            validate_request={"schema_version":"1.0","stage_manifest_path":str(stage),"allow_controlled_test":True,"allow_evaluation_only":True}
            vp=root/"validate.json"; vp.write_bytes(canonical_json(validate_request))
            validated=subprocess.run([sys.executable,"-X","utf8",str(ROOT/"scripts/evaluation_units.py"),"validate","--request",str(vp)],cwd=ROOT,capture_output=True,text=True)
            self.assertEqual(validated.returncode,0,validated.stdout+validated.stderr)
            from evaluation_units import load_evaluation_units_stage
            with self.assertRaises(WorkflowError) as error:
                load_evaluation_units_stage(stage,allow_controlled_test=True)
            self.assertEqual(error.exception.code, "evaluation_only_rejected")

    def _import_cli(self, folder: Path, fixture: dict, units: dict, stage_id: str) -> subprocess.CompletedProcess:
        units_path=folder/f"{stage_id}-units.json"; units_path.write_bytes(canonical_json(units))
        request={"schema_version":"1.0","manifest_path":str(fixture["manifest"]),"stage_id":stage_id,
            "candidate_stage_manifest_path":str(fixture["candidate_stage_manifest_path"]),
            "source_advance_manifest_path":str(fixture["source_advance_stage_manifest_path"]),
            "requirements_stage_manifest_path":str(fixture["requirements_stage_manifest_path"]),
            "units_path":str(units_path),"allow_controlled_test":True}
        request_path=folder/f"{stage_id}-request.json"; request_path.write_bytes(canonical_json(request))
        return subprocess.run([sys.executable,"-X","utf8",str(ROOT/"scripts/evaluation_units.py"),"import","--request",str(request_path)],cwd=ROOT,capture_output=True,text=True)

    def test_cli_rejects_bad_version_gapped_spans_and_changed_quote(self):
        with tempfile.TemporaryDirectory(prefix="eu-bad-") as temp:
            folder=Path(temp); fixture=prepare_evaluation_articles(folder,build_downstream=False)
            block=fixture["block"]; text=block["original_text"]; cut=max(2,len(text)//2)
            good={"anchor_block_id":block["block_id"],"source_spans":[{"block_id":block["block_id"],"start":0,"end":cut,"quote":text[:cut]},
                {"block_id":block["block_id"],"start":cut,"end":len(text),"quote":text[cut:]}],"display_text":"Explicit draft","correction_note":"Recorded transcription draft","translation":"译文","scoped_confirmations":[]}
            gapped={**good,"source_spans":[{**good["source_spans"][0],"end":cut-1,"quote":text[:cut-1]},good["source_spans"][1]]}
            tampered={**good,"source_spans":[{**good["source_spans"][0],"quote":"X"+text[1:cut]},good["source_spans"][1]]}
            cases=[("bad-version",{"schema_version":"2.0","units":[good]},"evaluation_units_invalid"),
                ("gapped",{"schema_version":"1.0","units":[gapped]},"evaluation_unit_order_invalid"),
                ("tampered",{"schema_version":"1.0","units":[tampered]},"evaluation_unit_span_mismatch"),
                ("duplicate",{"schema_version":"1.0","units":[good,good]},"evaluation_unit_duplicate")]
            for sid,doc,code in cases:
                result=self._import_cli(folder,fixture,doc,sid)
                self.assertNotEqual(result.returncode,0,result.stdout)
                self.assertEqual(json.loads(result.stdout)["code"],code)

    def test_cli_rejects_confirmation_scope_and_hash_mismatch(self):
        with tempfile.TemporaryDirectory(prefix="eu-confirm-") as temp:
            folder=Path(temp); fixture=prepare_evaluation_articles(folder,build_downstream=False)
            block=fixture["block"]; text=block["original_text"]; cut=max(1,len(text)//2)
            image=folder/"review-image.png"; image.write_bytes(b"synthetic review image bytes")
            pair=folder/"pair.json"; reconstruction=folder/"reconstruction.json"; question=folder/"question.json"; response=folder/"response.json"
            source_hash=block["source"]["sha256"]; translation="合成完整译文"
            reconstruction.write_bytes(canonical_json({"raw_source_parts":[block],"reconstructed_text":text,
                "reconstructed_text_sha256":hashlib.sha256(text.encode()).hexdigest(),"source_sha256":source_hash,
                "standard_id":fixture["manifest"].read_text(encoding="utf-8") and json.loads(fixture["manifest"].read_text(encoding="utf-8"))["standard_id"],
                "edition":json.loads(fixture["manifest"].read_text(encoding="utf-8"))["edition"],"pdf_page":block["source"]["pdf_page"],
                "image_path":str(image),"image_sha256":hashlib.sha256(image.read_bytes()).hexdigest()}))
            reconstruction_hash=hashlib.sha256(reconstruction.read_bytes()).hexdigest()
            pair.write_bytes(canonical_json({"source_text":text,"translation_text":translation,
                "source_text_sha256":hashlib.sha256(text.encode()).hexdigest(),"translation_text_sha256":hashlib.sha256(translation.encode()).hexdigest(),
                "source_reconstruction_path":str(reconstruction),"source_reconstruction_sha256":reconstruction_hash}))
            pair_hash=hashlib.sha256(pair.read_bytes()).hexdigest(); question_text="仅确认本片段的局部译文。"
            annotation={"scope":"local phrase","uncertain":False,"expected_findings":[]}
            question.write_bytes(canonical_json({"question_id":"Q1","question":question_text,"pair_path":str(pair),"pair_sha256":pair_hash,
                "image_path":str(image),"image_sha256":hashlib.sha256(image.read_bytes()).hexdigest(),"options":[{"choice":"1","proposed_annotation":annotation}]}))
            qhash=hashlib.sha256(question.read_bytes()).hexdigest()
            base_response={"question_id":"Q1","question_path":str(question),"question_sha256":qhash,"pair_path":str(pair),"pair_sha256":pair_hash,
                "source_text_sha256":hashlib.sha256(text.encode()).hexdigest(),"translation_text_sha256":hashlib.sha256(translation.encode()).hexdigest(),
                "image_sha256":hashlib.sha256(image.read_bytes()).hexdigest(),"actual_user_reply":"1","selected_choice":"1","annotation":annotation,
                "scoped_annotation_human_confirmed":True,"scope":question_text,"formal_workflow_imported":False,"human_reviewed":True,
                "pass_eligible":False,"evaluation_only":True,"h1_frozen":False,"professional_approval":False}
            response.write_bytes(canonical_json(base_response))
            unit={"anchor_block_id":block["block_id"],"source_spans":[{"block_id":block["block_id"],"start":0,"end":cut,"quote":text[:cut]},
                {"block_id":block["block_id"],"start":cut,"end":len(text),"quote":text[cut:]}],"display_text":text,"correction_note":"Transcription retained with explicit note.",
                "translation":translation,"scoped_confirmations":[{"question_path":str(question),"response_path":str(response)}]}
            result=self._import_cli(folder,fixture,{"schema_version":"1.0","units":[unit]},"confirmation-scope")
            self.assertEqual(json.loads(result.stdout)["code"],"evaluation_confirmation_scope_invalid")
            bad={**base_response,"question_sha256":"0"*64}; response.write_bytes(canonical_json(bad))
            result=self._import_cli(folder,fixture,{"schema_version":"1.0","units":[unit]},"confirmation-hash")
            self.assertEqual(json.loads(result.stdout)["code"],"evaluation_confirmation_hash_mismatch")


if __name__ == "__main__": unittest.main()
