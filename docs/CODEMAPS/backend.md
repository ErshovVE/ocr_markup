<!-- Generated: 2026-12-07 | Files scanned: 20 py (backend) + 18 tests | Token estimate: ~1150 -->

# Backend (FastAPI auto-labeling)

Entry point `backend/main.py`; run from repo root: `uvicorn backend.main:app --host 127.0.0.1 --port 8756 --reload` (absolute `backend.*` imports).
No auth (single-user local service, ADR-0002); optional `OCR_DATA_ROOT` confines input/output/alphabet paths.

## Routes
POST /run                   → main.run(RunRequest) → jobs.start_job → thread: pipeline.run | pipeline_vlm.run; 400/409/422; {job_id, warnings}
GET  /jobs/active           → jobs.get_active_job_id (frontend re-attaches after F5)
GET  /status/{job_id}       → jobs.status_dict (404); status running|done|error|cancelled
POST /jobs/{job_id}/cancel  → jobs.cancel_job (404/409); cooperative, checked between files/pages/lines/VLM calls
GET  /jobs/status_snapshot  → jobs.get_status_snapshot(output_dir) ← output_dir/_job_status.json (400/404; survives restart)
GET  /result/{job_id}       → jobs.get_job (404 unknown, 409 not done)
GET  /models/status         → models_status.get_status (paddle, surya, *_detector, tesseract, vlm_<id>)
POST /models/prepare        → models_status.prepare(name) (download in a thread; VLM names → 400)

RunRequest: input_dir, output_dir, score_threshold, preferred_model, lang ru|latin, latin_model_size,
  extract_pdf_text_layer, pdf_ocr_fallback, append_crop_size, normalize_labels, alphabet_file, detector_engine,
  engines + min_agree ("N of M"), mode consensus|vlm, vlm_engines + vlm_min_agree, iou_threshold,
  degrade_page_share/_seed/_min_contrast/_effects (text-layer pages only). Cross-field checks → 422.

## Key files
main.py — RunRequest validation, degrade_options(), _readiness_warnings, routes
jobs.py — JobState/JobParams registry (_jobs, one _active_job_id), _run_job picks pipeline by mode, atomic _write_snapshot
dataset_io.py — shared DatasetWriter, crop numbering/saving (lossless WebP), TSV sanitization, list_input_files, load_rgb_image
pipeline.py — run(...) → (good, review): detect → _process_boxes (batched recognize_* via _run_engines_with_timeout) → consensus.vote; PDFs: _process_pdf → _process_pdf_page (text layer + _degraded_page/choose_crop, or OCR)
pipeline_vlm.py — run(...) same callbacks: model-by-model passes, last pass resolves per page and writes via dataset_io.DatasetWriter
vlm_client.py — OpenAI-compatible chat (httpx, retries, size cap, downscale_page, VLM_ENDPOINT)
vlm_adapters.py — prompts + parsers: native spotting (paddleocr_vl, hunyuan_ocr) / layout (glm, dots, unlimited)
vlm_layout.py — region_boxes via backend.detector for "layout" models
vlm_consensus.py — group_by_iou, resolve (vlm_min_agree, no score fallback)
vlm_geometry.py — rect_polygon, polygon_bbox, bbox_iou, iou, clamped_bbox, scale_polygon
degrade.py — DegradeOptions, DEFAULT_EFFECTS, effects_errors/spec_errors, page_seed, maybe_degrade_page/degrade_page (Augraphy, GeometryChangedError), legible/choose_crop, preview CLI
pdf_extract.py — render_page, extract_page_text_lines (TextStyle), extract_page_text_boxes, page_text_layer_usable
text_layer_quality.py — word_ok/text_quality/page_is_usable (≥0.98), diagnose_layer (shared with scrapers)
labels.py — LABEL_NORMALIZATION, normalize_label, load_alphabet, out_of_alphabet (shared with doc-generator)
detector.py — Detector(engine paddle|surya|tesseract), thread-safe lazy heavy imports, TESSERACT_CMD
recognizers.py — recognize_{paddle,paddle_latin,surya,tesseract}_batch; thread-safe lazy imports; errors → ("", 0.0)
consensus.py — vote(results, threshold, preferred_model, min_agree) → bucket, text, engine, diverged
models_status.py — ModelState, disk-cache cross-check, check_tesseract, check_vlm_endpoint (cached TTL)
config.py — engines, timeouts, batch size, CROPS_PER_FOLDER=10000, VLM_ENGINES/VLM_ENGINE_META, resolve_tesseract

## Tests (backend/tests, 18 files incl. __init__.py)
consensus, pipeline (timeout, crop paths, multiline, pdf), jobs, main (API), models_status, pdf_extract,
text_layer_quality, labels, degrade, vlm_{adapters,client,consensus,pipeline,presets}. Untested by design:
detector.py/recognizers.py/vlm_layout.py (real models). Augraphy-dependent degrade tests: importorskip.
