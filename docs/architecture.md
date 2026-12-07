# Architecture

<p align="center">
  <strong>Language:</strong>
  <b>English</b> |
  <a href="ru/architecture.md">🇷🇺 Русский</a>
</p>

## Module map

Frontend (`frontend/`) — the Streamlit labeling app:

| File | Responsibility |
|---|---|
| `frontend/app.py` | Thin mode router: `st.set_page_config`, CSS, `init_session_state`, the mode-selection landing screen (`render_mode_landing`), routes into `render_generation_mode`/`render_manual_mode` |
| `frontend/src/models.py` | `ImageRecord` — data structure for a single image record |
| `frontend/src/backup.py` | `BackupManager` — creates, rotates, and restores backups of the annotation file |
| `frontend/src/annotations.py` | `AnnotationManager` — load/save annotations, status cache, record deletion; `save_as_handwritten` — exports an image as handwritten |
| `frontend/src/image_ops.py` | `load_and_resize_image` (cached image load) and `rotate_image` (90° rotation, clears the cache) |
| `frontend/src/hotkeys.py` | `register_hotkeys` — JS handler for the ←/→ hotkeys |
| `frontend/src/i18n.py` | `t`/`get_lang`/`set_lang`/`render_language_switch` — UI string localization (RU/EN) and the flag-based language switcher |
| `frontend/src/ui/list_view.py` | `render_image_list` — filtered, paginated image list |
| `frontend/src/ui/editor_view.py` | `render_image_editor` — the current image's editor: text, delete, rotate, navigation |
| `frontend/src/ui/sidebar.py` | `render_sidebar` — stats, save-all, backup management |
| `frontend/src/ui/manual_mode.py` | `render_manual_mode` — the manual-labeling flow: file/working-directory upload, `AnnotationManager` init, list/editor/sidebar |
| `frontend/src/ui/generation_view.py` | `render_generation_mode` — model status (Paddle/Surya/Tesseract + VLM engines), the "Classic / VLM" run-type radio and both run forms, OCR run/status, handoff into manual mode without a file_uploader |

Backend (`backend/`) — the FastAPI OCR-consensus spike: see `backend/README.md`.

There are **two auto-labeling paths**, chosen by `mode` in `/run`
(`jobs.start_job` picks the `run_fn`; `JobState` and the progress tracker are
shared):

| Path | Module | How it works |
|---|---|---|
| `mode="consensus"` (default) | `backend/pipeline.py` | per page: detector → line crops → every engine gets the batch of crops (`recognize_*_batch`, engines in parallel) → `consensus.vote` per line |
| `mode="vlm"` | `backend/pipeline_vlm.py` | model by model over the whole folder: page (or detector line crop) → HTTP call to the model → response parser; the last model's pass does the IoU grouping of all models per page and writes |

VLM-mode modules: `vlm_client.py` (OpenAI-compatible HTTP), `vlm_adapters.py`
(prompts + per-model response parsers), `vlm_geometry.py` (`iou` /
`clamped_bbox` / `rect_polygon`; `clamped_bbox` also backs
`pipeline.crop_by_polygon`, the crop helper of both paths), `vlm_consensus.py`
(IoU box grouping + majority text vote), `vlm_layout.py` (line boxes for the
`layout` engines GLM-OCR/dots.ocr/Unlimited-OCR via the `paddle` detector — not
unit-tested, like `detector.py`). All five models are served by one llama.cpp
`llama-server` in router mode (at most one model in memory); presets, model
download and setup live in `scripts/vlm/` and the `vlm-cpu`/`vlm-gpu` compose
profiles.

## Data formats

### Annotation file (`rec.txt` / `review.txt` / uploaded .txt)
Tab-separated format, one line per image:
```
relative_path\tannotation_text
```
Optionally with the crop size in pixels appended — `relative_path\tannotation_text\twidth\theight` (auto-labeling output with `append_crop_size=true` in `/run`, see `backend/dataset_io.py::dataset_line`). On load the trailing `\t<int>\t<int>` is split off the text into `ImageRecord.crop_size` and written back on save — only for lines that had it; rotating an image by 90° swaps width and height. `handwritten.txt` keeps it the same way. When handing off from auto-labeling into manual mode (`generation_view.py::_build_manager_from_output`), edits are stored in `output_dir/review.txt` (loaded first if present, with only missing crops supplemented from `good.txt`/`needs_review.txt`).
Source: `AnnotationManager.load_from_file` (`frontend/src/annotations.py`), `AnnotationManager.save_changes` (`frontend/src/annotations.py`).

### `status_cache.txt`
One image filename (not a path) per line — the list of images with `is_marked=True`. Located at `base_dir/<first_path_segment>/status_cache.txt`, where `<first_path_segment>` is taken from the first component of the relative path of the first loaded record.
Source: `AnnotationManager._load_status_cache` (`frontend/src/annotations.py`).

### `handwritten.txt`
Tab-separated, append-only file with duplicate checking by exact line match:
```
handwritten_images/relative_path\tannotation_text
```
Accompanied by a physical copy of the image under `base_dir/handwritten_images/`.
Source: `save_as_handwritten` (`frontend/src/annotations.py`).

### `.backups/metadata.json`
JSON with a `"backups"` key — a list of `{file, timestamp, operation, original}` objects, rotated down to `max_backups` entries (default 5).
Source: `BackupManager` (`frontend/src/backup.py`).

## Known fragile couplings

### Image cache coupling (`frontend/src/image_ops.py`)
`load_and_resize_image` is decorated with `@st.cache_data`. After saving a rotated file, `rotate_image` calls `load_and_resize_image.clear()`, which resets **the entire** cache for that function (not just the specific `image_path`), so the next render re-reads the file from disk instead of returning a stale cached preview. Both functions must live in the same module — if `load_and_resize_image` is ever duplicated or re-decorated elsewhere, `.clear()` stops working on the right cache instance, and rotated images will silently show a stale preview with no error in the logs.

### Hotkeys coupled to button text (`frontend/src/hotkeys.py` ↔ `frontend/src/ui/editor_view.py`)
The JS handler in `register_hotkeys` (`frontend/src/hotkeys.py`) finds navigation buttons purely by a literal match of the `←`/`→` characters in `btn.textContent` — it does not use `id`/`key`. Navigation buttons are created in `render_image_editor` (`frontend/src/ui/editor_view.py`, the `st.button("←", ...)` and `st.button("→", ...)` lines). If that button text changes even cosmetically (a space, an emoji), the hotkeys silently stop working — with no errors. This is exactly why these two glyphs stay hardcoded rather than going through `frontend/src/i18n.py`: they're language-independent by design, on purpose.

### Shared dataset I/O (`backend/dataset_io.py`)
Both `backend/pipeline.py` and `backend/pipeline_vlm.py` share `DatasetWriter`, `crop_by_polygon`, `is_big_enough`, `list_input_files`, `load_rgb_image`, and crop numbering (`resume_img_count`/`crop_paths`/`save_crop`) through `backend/dataset_io.py`, so both auto-labeling paths write identical `good.txt`/`needs_review.txt`/`debug.jsonl` lines and share one resumable crop-numbering scheme across `crops/`.
