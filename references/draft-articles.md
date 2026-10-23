# Draft articles (#8)

Build Chinese and bilingual review drafts from the current #6 ready scope:

```text
python scripts/draft_articles.py build --request <request.json>
```

The request follows `schemas/draft_articles_request.schema.json`. Its `expected_block_ids` must cover the complete current `ready_for_draft` scope from the bound #6 stage. Translation stage manifests are optional for non-Chinese sources; every supplied translation is revalidated through `workflow_task.load_translation_stage`, including its current source chain and trace. A missing translation is rendered as an explicit placeholder and reported as `incomplete`. Chinese source is copied into the Chinese and bilingual drafts with `translation_required=false`.

The stage writes `source.md`, `zh.md`, `bilingual.md`, `translation-report.json`, and `stage-manifest.json` under the registered job's `workflow-stages/<stage_id>/`. Every block keeps its stable ID and physical-page source locator; rendered blocks sort by physical page, `read_order`, then ID. Token differences are reported per block for numbers, units, comparison operators, formulas/equations, and protected tokens. The report binds job/source identity and carries each translation's task, attempt, producer, evidence kind, execution kind, and test-only state. It always preserves `human_review_status=unreviewed` and `review_status=draft`; a token match does not establish semantic accuracy or approval.

Downstream consumers use `draft_articles.load_articles_stage(stage_manifest_path, allow_controlled_test=...)`. It revalidates the stage, #6 source scope, and each #7 translation stage, then recomputes the output report and Markdown from those current inputs. It does not trust a saved pass/status field. Controlled evidence propagates `test_only=true` and requires the caller's explicit test authorization.
