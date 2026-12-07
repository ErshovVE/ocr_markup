# Tests and linting

<p align="center">
  <strong>Language:</strong>
  <b>English</b> |
  <a href="ru/testing.md">🇷🇺 Русский</a>
</p>

## Installing dev dependencies

```bash
pip install -r requirements-dev.txt
```

## Tests

```bash
pytest
pytest --cov=src --cov=backend --cov-report=term-missing
```

Tests cover:
- `frontend/tests/`: `src/` (`models`, `backup`, `annotations`, `image_ops`, `generation_view` handoff/`review.txt`) and the dataset scrapers (`scripts/scrape/commons.py`, `scripts/scrape/stroyinf.py`)
- `backend/tests/`: `main.py` (API validation, `OCR_DATA_ROOT`, `alphabet_file`), `consensus.py`, `labels.py`, `text_layer_quality.py`, `pdf_extract.py`, `models_status.py`, `jobs.py` (with `pipeline.run` mocked), `pipeline.py` & `dataset_io.py` (engine timeout, multiline Surya drop, PDF routing, crop naming/resume), `degrade.py`, and the full VLM stack (`vlm_adapters.py`, `vlm_client.py`, `vlm_consensus.py`, `vlm_geometry.py`, `pipeline_vlm.py`, `scripts/vlm/models.ini` presets).

`backend/detector.py`, `backend/recognizers.py`, and `backend/vlm_layout.py` aren't unit-tested —
they lazily import heavy ML dependencies (PaddleOCR, SuryaOCR, pytesseract)
only inside their methods and need real models/a system Tesseract, which
doesn't fit unit tests (see `backend/README.md`). `backend/pdf_extract.py`
uses `pypdfium2` — a light, self-contained library with no downloadable
models or system binaries — so unlike the above, it's fully unit-tested
against synthetic PDFs (`pypdfium2` and `numpy` were added to
`requirements-dev.txt` specifically for this).

`backend/degrade.py` (page degradation, `backend/tests/test_degrade.py`): the line
legibility check, effect-spec validation, page seeds, the text-layer path of
`pipeline.run` (with the degradation call mocked) and the `degrade_*` request
validation run without Augraphy. The few tests that need real Augraphy (page
geometry, the default effect set, the preview CLI, API validation of the default
set) are `pytest.importorskip("augraphy")` — `augraphy` (numba, scikit-image, …)
is deliberately not in `requirements-dev.txt`; it comes with
`backend/requirements.txt`, so run those in the backend environment/image.

## Linting

[ruff](https://docs.astral.sh/ruff/) is used both as the linter and the
formatter (`pyproject.toml`, `[tool.ruff]` section):

```bash
ruff check .
ruff format .
```

The pyupgrade rules (`UP`) are deliberately disabled — the project
intentionally keeps `Dict`/`List`/`Optional` from `typing` instead of
`dict`/`list`/`X | None`, and `UP` would suggest rewriting that.
