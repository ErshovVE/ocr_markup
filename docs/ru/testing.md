# Тесты и линтер

<p align="center">
  <strong>Language:</strong>
  <a href="../testing.md">English</a> |
  <b>🇷🇺 Русский</b>
</p>

## Установка dev-зависимостей

```bash
pip install -r requirements-dev.txt
```

## Тесты

```bash
pytest
pytest --cov=src --cov=backend --cov-report=term-missing
```

Тесты покрывают:
- `frontend/tests/`: `src/` (`models`, `backup`, `annotations`, `image_ops`, handoff/`review.txt` в `generation_view`) и скрейперы датасета (`scripts/scrape/commons.py`, `scripts/scrape/stroyinf.py`);
- `backend/tests/`: `main.py` (валидация API, `OCR_DATA_ROOT`, `alphabet_file`), `consensus.py`, `labels.py`, `text_layer_quality.py`, `pdf_extract.py`, `models_status.py`, `jobs.py` (с моком `pipeline.run`), `pipeline.py` и `dataset_io.py` (таймаут движков, отброс многострочных боксов Surya, маршрутизация PDF, нумерация/резюмирование кропов), `degrade.py`, а также весь VLM-стек (`vlm_adapters.py`, `vlm_client.py`, `vlm_consensus.py`, `vlm_geometry.py`, `pipeline_vlm.py`, пресеты `scripts/vlm/models.ini`).

`backend/detector.py`, `backend/recognizers.py` и `backend/vlm_layout.py` не тестируются — они лениво
импортируют тяжёлые ML-зависимости (PaddleOCR, SuryaOCR, pytesseract) только
внутри методов и требуют реальных моделей/системного Tesseract, что не подходит
для юнит-тестов (см. `backend/README.md`). `backend/pdf_extract.py`
использует `pypdfium2` — лёгкую самодостаточную библиотеку без скачиваемых
моделей и системных бинарников — поэтому, в отличие от них, полностью
юнит-тестируется на синтетических PDF (`pypdfium2` и `numpy` добавлены в
`requirements-dev.txt` именно для этого).

`backend/degrade.py` (порча страниц, `backend/tests/test_degrade.py`): проверка
читаемости строки, проверка описаний эффектов, сиды страниц, путь текстового слоя в
`pipeline.run` (вызов порчи подменён) и проверка полей `degrade_*` в запросе идут без
Augraphy. Немногие тесты, которым нужна настоящая Augraphy (геометрия страницы, набор
эффектов по умолчанию, команда предпросмотра, проверка набора по умолчанию в API), —
`pytest.importorskip("augraphy")`: `augraphy` (numba, scikit-image, …) намеренно не
входит в `requirements-dev.txt`, она ставится с `backend/requirements.txt`, так что эти
тесты запускаются в окружении/образе backend.

## Линтер

[ruff](https://docs.astral.sh/ruff/) используется и как линтер, и как
форматтер (`pyproject.toml`, секция `[tool.ruff]`):

```bash
ruff check .
ruff format .
```

Правила pyupgrade (`UP`) намеренно не включены — проект сознательно сохраняет
`Dict`/`List`/`Optional` из `typing` вместо `dict`/`list`/`X | None`
и `UP` предлагал бы это переписать.
