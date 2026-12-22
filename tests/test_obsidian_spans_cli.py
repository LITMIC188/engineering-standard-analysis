import copy, hashlib, json, subprocess, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "obsidian_render.py"
PUBLISH_SCRIPT = ROOT / "scripts" / "obsidian_publish.py"


def save(path: Path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class FrozenSpanRenderCLI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.vault = self.base / "vault"
        self.vault.mkdir()
        self.source = self.base / "source.txt"
        self.source.write_text(
            "5.1 General\n温度 Requirement shall apply\nwhen installed.\n"
            "Documentation: https://www.iso.org/standard/12345.html\n"
            "8.3.1 Figure caption\nFigure 1a Maximum 1 m\n",
            encoding="utf-8",
        )
        self.source_hash = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.locator = "text document"
        self.ref = {
            "file": str(self.source), "sha256": self.source_hash,
            "pdf_page": None, "page_kind": "text", "locator": self.locator,
        }
        self.clauses = {
            "schema_version": "2.0", "standard_id": "SYN-SPANS", "edition": "1",
            "source": {"file": str(self.source), "sha256": self.source_hash},
            "blocks": [
                {"block_id": "H51", "clause_id": "5.1", "kind": "heading", "source_lang": "en", "original_text": "5.1 General", "source": dict(self.ref)},
                {"block_id": "B51A", "clause_id": "5.1", "kind": "paragraph", "source_lang": "en", "original_text": "温度 Requirement shall apply", "source": dict(self.ref)},
                {"block_id": "B51B", "clause_id": "5.1", "kind": "paragraph", "source_lang": "en", "original_text": "when installed.", "source": dict(self.ref)},
                {"block_id": "URL1", "clause_id": "5.1", "kind": "paragraph", "source_lang": "en", "original_text": "Documentation: https://www.iso.org/standard/12345.html", "source": dict(self.ref)},
                {"block_id": "H831", "clause_id": "8.3.1", "kind": "heading", "source_lang": "en", "original_text": "8.3.1 Figure caption", "source": dict(self.ref)},
                {"block_id": "FIG1", "clause_id": "8.3.1", "kind": "figure", "source_lang": "en", "original_text": "Figure 1a Maximum 1 m", "source": dict(self.ref)},
            ],
        }
        self.clauses_path = self.base / "clauses.json"
        save(self.clauses_path, self.clauses)
        from sys import path as syspath
        syspath.insert(0, str(ROOT / "scripts"))
        import verify_source
        self.article = self.base / "article.md"
        self.article.write_bytes(verify_source.canonical_source_article(self.clauses))
        self.registry = {
            "schema_version": "1.0", "source_sha256": self.source_hash,
            "headings": [
                {"heading_id": "HEAD-51", "block_id": "H51", "clause_id": "5.1", "title": "5.1 General", "level": 1, "order": 1, "source": dict(self.ref)},
                {"heading_id": "HEAD-831", "block_id": "H831", "clause_id": "8.3.1", "title": "8.3.1 Figure caption", "level": 2, "order": 2, "source": dict(self.ref)},
            ],
        }
        self.registry_path = self.base / "registry.json"
        save(self.registry_path, self.registry)
        clauses_sha = hashlib.sha256(json.dumps(self.clauses, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        article_sha = hashlib.sha256(self.article.read_bytes()).hexdigest()
        registry_sha = hashlib.sha256(json.dumps(self.registry, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.verified_path = self.base / "verified.json"
        save(self.verified_path, {
            "schema_version": "1.0", "source_file": str(self.source), "source_sha256": self.source_hash,
            "source_complete": True, "review_status": "source_checked",
            "source_review": {"reviewer": "fixture", "reviewed_at": "2026-01-01", "approval_evidence": "synthetic fixture"},
            "article_path": str(self.article), "article_sha256": article_sha,
            "clauses_sha256": clauses_sha, "heading_registry_sha256": registry_sha,
            "checklist": [{"id": "P1", "status": "complete"}],
            "expected_inventory": {"pages": [self.locator], "chapters": ["5.1", "8.3.1"], "normative_annexes": [], "tables": [], "figures": [], "references": []},
            "blockers": [],
        })
        spans = [
            self.span(1, "B51A", "5.1", "温度 Requirement shall apply"),
            self.span(2, "B51B", "5.1", "when installed."),
            self.span(3, "FIG1", "8.3.1", "Figure 1a Maximum 1 m"),
        ]
        self.row = {
            "requirement_id": "R-SPAN-1", "source_binding_mode": "frozen_block_spans_v1",
            "block_id": "B51A", "heading_id": "HEAD-51", "clause_id": "5.1",
            "summary": "Apply the requirement, including the cited figure limit.",
            "quote": "\n".join(x["quote"] for x in spans), "source_spans": spans,
            "applicability": "applicable", "requirement_level": "mandatory", "source_verified": True,
            "review_status": "draft", "source": {**self.ref, "standard_id": "SYN-SPANS", "edition": "1"},
            "reference_ids": ["ISO 999"],
            "agent_engineering_notes": [{"note": "Engineering interpretation remains open."}, {"note": "Retain source wording."}],
        }
        self.base_row = copy.deepcopy(self.row)
        self.requirements = {
            "schema_version": "2.0", "standard_id": "SYN-SPANS", "edition": "1", "source_complete": True,
            "reference_closure": {"references": [{"reference_id": "ISO 999", "status": "pending", "resolution_review": {"status": "pending"}}]},
            "requirements": [self.row],
        }
        self.base_requirements = copy.deepcopy(self.requirements)
        self.req_path = self.base / "requirements.json"
        save(self.req_path, self.requirements)
        self.stage = self.base / "staging"
        self.request = {
            "interface_id": "B-接口-02", "interface_name": "render_obsidian_markdown", "job_id": "SPAN-JOB",
            "schema_version": "1.0", "vault_root": str(self.vault), "target_scope": "SYN-SPANS/draft/SPAN-JOB",
            "source_sha256": self.source_hash, "dry_run": True,
            "payload": {"verified_source_path": str(self.verified_path), "clauses_path": str(self.clauses_path),
                        "requirements_path": str(self.req_path), "titles_registry_path": str(self.registry_path),
                        "article_path": str(self.article), "staging_dir": str(self.stage)},
        }

    def tearDown(self):
        self.tmp.cleanup()

    def span(self, sequence, block_id, clause_id, quote):
        block = next(b for b in self.clauses["blocks"] if b["block_id"] == block_id)
        start = block["original_text"].index(quote)
        return {"sequence": sequence, "block_id": block_id, "clause_id": clause_id,
                "start": start, "end": start + len(quote), "quote": quote,
                "source": dict(block["source"])}

    def invoke(self, req=None):
        save(self.req_path, self.requirements)
        save(self.base / "request.json", req or self.request)
        return subprocess.run([sys.executable, str(SCRIPT), str(self.base / "request.json")],
                              capture_output=True, text=True, encoding="utf-8", errors="replace")

    def invoke_publish(self, request):
        path = self.base / "publish-request.json"
        save(path, request)
        return subprocess.run([sys.executable, str(PUBLISH_SCRIPT), str(path)],
                              capture_output=True, text=True, encoding="utf-8", errors="replace")

    def test_opt_in_multi_block_cross_clause_source_renders_with_citations_and_pending_context(self):
        cp = self.invoke()
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        result = json.loads(cp.stdout)["result"]
        self.assertTrue(result["ok"])
        note = self.stage / "SYN-SPANS/draft/SPAN-JOB/04_要求/R-SPAN-1.md"
        text = note.read_text(encoding="utf-8")
        self.assertIn("B51A", text); self.assertIn("B51B", text); self.assertIn("FIG1", text)
        self.assertIn("Figure 1a Maximum 1 m", text); self.assertIn("text document", text)
        self.assertIn("源语全文：[[SYN-SPANS/draft/SPAN-JOB/01_原文|01_原文]]", text)
        self.assertNotIn("源语全文：[[01_原文]]", text)
        original_note = self.stage / "SYN-SPANS/draft/SPAN-JOB/01_原文.md"
        self.assertIn("https://www.iso.org/standard/12345.html", original_note.read_text(encoding="utf-8"))
        self.assertIn("Engineering interpretation remains open.", text)
        self.assertIn("ISO 999", text); self.assertIn("pending", text)
        self.assertIn("Engineering interpretation remains open.", text)
        self.assertIn("Retain source wording.", text)
        self.assertNotIn('{"note":', text)
        fm = json.loads(text.split("---", 2)[1])
        self.assertEqual(fm["esa_review_status"], "draft")
        self.assertFalse(fm.get("human_reviewed", False)); self.assertFalse(fm.get("professional_signoff", False))
        publish_request = copy.deepcopy(self.request)
        publish_request["payload"].update({"publish_policy": {"require_approved": False}})
        publish_cp = self.invoke_publish(publish_request)
        self.assertEqual(publish_cp.returncode, 0, publish_cp.stdout + publish_cp.stderr)
        published = json.loads(publish_cp.stdout)
        self.assertEqual(published["interface_id"], "B-接口-05")
        self.assertTrue(published["result"]["details"]["preflight_valid"])
        self.assertEqual(published["result"]["details"]["write_count"], 0)
        self.assertEqual(list(self.vault.iterdir()), [])

    def test_invalid_span_bindings_and_modes_are_rejected_by_public_cli(self):
        mutations = [
            ("wrong block", lambda r: r["source_spans"][0].update(block_id="NOPE")),
            ("wrong quote", lambda r: r["source_spans"][0].update(quote="fabricated")),
            ("wrong page", lambda r: r["source_spans"][0]["source"].update(pdf_page=9)),
            ("wrong hash", lambda r: r["source_spans"][0]["source"].update(sha256="0" * 64)),
            ("wrong requirement source", lambda r: r["source"].update(locator="PDF page 99")),
            ("wrong offset", lambda r: r["source_spans"][0].update(start=True)),
            ("wrong sequence", lambda r: r["source_spans"][1].update(sequence=3)),
            ("false cross-clause attribution", lambda r: r["source_spans"][2].update(clause_id="5.1")),
            ("wrong heading", lambda r: r.update(heading_id="HEAD-831")),
            ("unknown mode", lambda r: r.update(source_binding_mode="future_mode")),
            ("approved row", lambda r: r.update(review_status="approved")),
        ]
        for label, mutate in mutations:
            with self.subTest(label=label):
                self.stage = self.base / ("staging-" + label.replace(" ", "-"))
                self.row = copy.deepcopy(self.base_row)
                self.requirements = copy.deepcopy(self.base_requirements)
                self.requirements["requirements"] = [self.row]
                mutate(self.row)
                cp = self.invoke()
                self.assertNotEqual(cp.returncode, 0, cp.stdout + cp.stderr)
                self.assertFalse(self.stage.exists())
                self.row = copy.deepcopy(self.base_row)
                self.requirements = copy.deepcopy(self.base_requirements)

    def test_document_rejects_mixed_binding_modes(self):
        legacy = {"requirement_id":"R-LEGACY", "block_id":"H51", "clause_id":"5.1", "summary":"Legacy row.", "quote":"5.1 General", "applicability":"applicable", "source_verified":True, "review_status":"draft", "source":{**self.ref,"standard_id":"SYN-SPANS","edition":"1"}}
        self.requirements["requirements"].append(legacy)
        self.stage = self.base / "mixed-mode-staging"
        cp = self.invoke()
        self.assertNotEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        self.assertFalse(self.stage.exists())

    def test_changed_existing_staging_output_is_structured_write_conflict(self):
        first = self.invoke()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.row["summary"] = "Changed summary causes a stale staging conflict."
        second = self.invoke()
        self.assertEqual(second.returncode, 2, second.stdout + second.stderr)
        result = json.loads(second.stdout)["result"]
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "WRITE_CONFLICT")
        self.assertEqual(result["error"]["message"], "staging 文件已存在且内容不同")
        self.assertIsInstance(result["error"]["details"]["path"], str)

    def _replace_url_line_and_refresh_integrity(self, replacement):
        old = "Documentation: https://www.iso.org/standard/12345.html"
        new = "Location: " + replacement
        self.source.write_text(self.source.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
        self.source_hash = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.ref["sha256"] = self.source_hash
        self.clauses["source"]["sha256"] = self.source_hash
        for block in self.clauses["blocks"]:
            if block["original_text"] == old:
                block["original_text"] = new
            block["source"].update(self.ref)
        save(self.clauses_path, self.clauses)
        self.article.write_bytes(__import__("verify_source").canonical_source_article(self.clauses))
        self.registry["source_sha256"] = self.source_hash
        for heading in self.registry["headings"]:
            heading["source"].update(self.ref)
        save(self.registry_path, self.registry)
        verified = json.loads(self.verified_path.read_text(encoding="utf-8"))
        verified.update({"source_sha256": self.source_hash, "article_sha256": hashlib.sha256(self.article.read_bytes()).hexdigest(),
                         "clauses_sha256": hashlib.sha256(json.dumps(self.clauses, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                         "heading_registry_sha256": hashlib.sha256(json.dumps(self.registry, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()})
        save(self.verified_path, verified)
        self.row["source"].update(self.ref)
        for span in self.row["source_spans"]:
            span["source"].update(self.ref)
        self.base_row = copy.deepcopy(self.row)
        self.requirements["requirements"] = [self.row]
        self.base_requirements = copy.deepcopy(self.requirements)
        self.request["source_sha256"] = self.source_hash

    def test_http_source_url_is_allowed_but_absolute_drive_and_file_urls_are_rejected(self):
        for path in (r"C:\private\source.pdf", "file:///C:/private/source.pdf"):
            with self.subTest(path=path):
                self._replace_url_line_and_refresh_integrity(path)
                self.stage = self.base / ("unsafe-path-" + str(len(path)))
                cp = self.invoke()
                self.assertNotEqual(cp.returncode, 0, cp.stdout + cp.stderr)
                result = json.loads(cp.stdout)["result"]
                self.assertEqual(result["error"]["code"], "LINK_TARGET_MISSING")
                self.assertFalse(self.stage.exists())
                self._replace_url_line_and_refresh_integrity("https://www.iso.org/standard/12345.html")

    def test_legacy_single_block_path_remains_supported(self):
        legacy = {"requirement_id":"R-LEGACY", "block_id":"H51", "clause_id":"5.1", "summary":"Legacy single-block requirement.", "quote":"5.1 General", "applicability":"applicable", "requirement_level":"mandatory", "source_verified":True, "review_status":"draft", "source":{**self.ref,"standard_id":"SYN-SPANS","edition":"1"}}
        self.requirements["requirements"] = [legacy]
        cp = self.invoke()
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        self.assertTrue((self.stage / "SYN-SPANS/draft/SPAN-JOB/04_要求/R-LEGACY.md").is_file())


if __name__ == "__main__":
    unittest.main()









