# OCR source candidates

`source_ocr.py` handles registered PDFs that need page rendering and local OCR. It writes only beneath the registered job at `source-stages/<stage_id>/`. Its output remains an unreviewed candidate package; OCR confidence is a routing signal and an empty OCR result does not prove a page is blank.

## Request

Run the CLI with a UTF-8 JSON request:

```powershell
python -X utf8 scripts/source_ocr.py --request <absolute-request.json>
```

Required fields are `schema_version: "1.0"`, `manifest_path`, `stage_id`, `backend_config_path`, and `input_kind` (`synthetic` or `user_provided`). Optional fields are `source_lang` (default `und`), `render_dpi` (default 150; integer 72–300), `minimum_confidence` (default 0.8; number 0–1), and `timeout_seconds` (default 120; integer 1–1800). Validate requests with `schemas/source_ocr_request.schema.json`.

The backend configuration is a separate, locally maintained file whose contents are hashed into the stage manifest. For `rapidocr_onnxruntime`, it contains `schema_version`, `backend_kind`, `python_executable`, `renderer_executable`, and `models.det`, `.cls`, `.rec`; each model has an absolute `path` and declared `sha256`. The adapter verifies each path and digest before running. The configured Python must report RapidOCR version 1.4.4. The configured renderer is invoked as pdftoppm with an argument list; no shell is used. The adapter does not discover executables or models, install software, download files, or run commands found in source documents.

Automatic tests may select `backend_kind: "controlled_test"`, with `renderer_arguments`, `worker_command`, and an empty `models` object. This explicit test protocol uses a renderer process that accepts `--pdf`, `--output-dir`, `--dpi`, and `--expected-pages`, then writes `page-1.png` through the registered page count. The worker receives one JSON object per page on stdin (`schema_version`, `page`, `image_path`, and `image_sha256`) and returns exactly one JSON object on stdout with the same page, `component: "controlled-test-worker"`, `component_version`, and a `result` array. A result item contains `text`, `confidence`, and `bbox`. This mode is valid only for `input_kind: "synthetic"`; its execution marker is always `controlled_test`.

The RapidOCR worker receives the same page fields plus explicit model paths and hashes, rechecks the image and models, initializes the pinned local component with one CPU thread and CUDA/DML disabled, then returns the component/runtime version and recognized records. Its interpreter runs without inherited `PYTHONPATH` or `PYTHONHOME`. Only a successful, version-verified invocation can produce `execution_kind: "actual_local"`.

## Outputs and failure handling

Successful stages contain `pages/page-NNNN.png`, `raw/ocr.json`, `candidates.json`, `inventory.json`, `preview.md`, `backend-run.json`, and a final `stage-manifest.json`. The stage manifest binds the registered PDF, job artifacts, policy, backend configuration and models (or controlled worker inputs) to their hashes. Every page appears in page order with image path and SHA. Empty, low-confidence, and failed OCR pages remain explicitly marked; a per-page worker timeout or non-zero exit does not hide the page image or other successful pages. Page filenames from pdftoppm are sorted by their numeric suffix, and duplicate, missing, extra, linked, or non-PNG files are rejected.

RapidOCR geometry is measured in the rendered page image's pixels from its top-left corner. Candidate `source.bbox` is the enclosing `[left, top, right, bottom]` rectangle; the raw record preserves the original quadrilateral. It is not PDF-point geometry, and rectangles from different render settings cannot establish alignment without an explicit coordinate conversion. Unknown geometry remains null.

CLI exit codes follow the source pipeline: 0 means the candidate package was committed (page-level failures can still be present), 2 means a required backend or page-image dependency is blocked, 3 means an invalid request/configuration/path, and 4 means an existing or changed stage conflicts. The stdout JSON reports status, code, output files, and next steps. A blocked run does not create a candidate stage; use a new stage ID after correcting configuration. Existing committed files are never overwritten.
