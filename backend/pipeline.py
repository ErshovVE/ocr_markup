import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple

import numpy as np
import pypdfium2 as pdfium

from backend import degrade as page_degrade
from backend import pdf_extract
from backend.config import (
    DEFAULT_ENGINES,
    DEFAULT_MIN_AGREE,
    DETECTOR_CALL_TIMEOUT_SECONDS,
    ENGINE_CALL_TIMEOUT_SECONDS,
    RECOGNITION_BATCH_SIZE,
)
from backend.consensus import vote
from backend.dataset_io import (
    MIN_CROP_PIX,
    DatasetWriter,
    crop_by_polygon,
    crop_paths,
    dataset_line,
    finalize_line,
    is_big_enough,
    list_input_files,
    load_rgb_image,
    report_error,
    resume_img_count,
    save_crop,
)
from backend.detector import DEFAULT_DETECTOR_ENGINE, Detector
from backend.recognizers import (
    DEFAULT_LATIN_MODEL_SIZE,
    EMPTY_RESULT,
    recognize_paddle_batch,
    recognize_paddle_latin_batch,
    recognize_surya_batch,
    recognize_tesseract_batch,
)

# Обратная совместимость для тестов, импортирующих приваты из backend.pipeline.
_crop_paths = crop_paths
_dataset_line = dataset_line
_finalize_line = finalize_line
_is_big_enough = is_big_enough
_resume_img_count = resume_img_count
_save_crop = save_crop

__all__ = [
    "MIN_CROP_PIX",
    "crop_by_polygon",
    "list_input_files",
    "reset_engine_guard",
    "run",
]

logger = logging.getLogger(__name__)

# recognize_* каждого движка ходят в один общий module-level предиктор
# (backend/recognizers.py::_Engines) — он не thread-safe. Пер-движковый лок
# гарантирует, что даже когда прошлый вызов завис и его поток брошен,
# следующий вызов того же движка НЕ войдёт в предиктор параллельно: он ждёт лок
# только до общего дедлайна батча и затем завершается, освобождая память кропов.
_ENGINE_LOCKS: Dict[str, threading.Lock] = {
    "paddle": threading.Lock(),
    "surya": threading.Lock(),
    "tesseract": threading.Lock(),
    "detector": threading.Lock(),
}
_MAX_ENGINE_TIMEOUT_STREAK = 3
_engine_timeout_streak: Dict[str, int] = {}
_engine_disabled: set = set()


@dataclass
class _RunConfig:
    threshold: float
    preferred_model: Optional[str]
    lang: str
    latin_model_size: str
    tesseract_lang: str
    engines: Sequence[str]
    min_agree: int
    detector_engine: str
    extract_pdf_text_layer: bool
    pdf_ocr_fallback: bool
    degrade: Optional[page_degrade.DegradeOptions]


@dataclass
class _RunCallbacks:
    on_line_done: Optional[Callable[[str, bool], None]] = None
    on_error: Optional[Callable[[str], None]] = None
    should_cancel: Optional[Callable[[], bool]] = None

    def cancelled(self) -> bool:
        return bool(self.should_cancel and self.should_cancel())


def reset_engine_guard() -> None:
    """Сбрасывает счётчики зависаний движков — вызывается в начале run()."""
    _engine_timeout_streak.clear()
    _engine_disabled.clear()


def _run_engines_with_timeout(
    calls: Dict[str, Tuple[Callable, tuple]],
    timeout: float,
    source_label: str,
    on_error: Optional[Callable[[str], None]] = None,
    empty_result: object = EMPTY_RESULT,
) -> Dict[str, object]:
    """Запускает несколько вызовов параллельно с общим таймаутом на все вместе.

    Одноразовый поток на вызов вместо ThreadPoolExecutor: зависший вызов теряет
    только свой поток. Лок движка берётся с ограниченным таймаутом до дедлайна,
    чтобы следующие потоки не копились бесконечно за зависшим предшественником.
    """
    active = {name: spec for name, spec in calls.items() if name not in _engine_disabled}
    result_box: Dict[str, object] = {}
    deadline = time.monotonic() + timeout

    def make_target(name: str, fn: Callable, args: tuple) -> Callable[[], None]:
        def target() -> None:
            lock = _ENGINE_LOCKS.get(name)
            if lock is None:
                result_box[name] = fn(*args)
                return
            wait = max(0.0, deadline - time.monotonic())
            if not lock.acquire(timeout=wait):
                return
            try:
                result_box[name] = fn(*args)
            finally:
                lock.release()

        return target

    threads = {
        name: threading.Thread(
            target=make_target(name, fn, args), daemon=True, name=f"ocr-engine-{name}"
        )
        for name, (fn, args) in active.items()
    }
    for thread in threads.values():
        thread.start()

    results: Dict[str, object] = {name: empty_result for name in calls}
    for name, thread in threads.items():
        remaining = max(0.0, deadline - time.monotonic())
        thread.join(remaining)
        if thread.is_alive() or name not in result_box:
            _handle_engine_timeout(name, timeout, source_label, on_error)
            results[name] = empty_result
        else:
            if name in _ENGINE_LOCKS:
                _engine_timeout_streak[name] = 0
            results[name] = result_box[name]
    return results


def _handle_engine_timeout(
    name: str, timeout: float, source_label: str, on_error: Optional[Callable[[str], None]]
) -> None:
    report_error(on_error, f"Таймаут {timeout}с у движка {name}: {source_label}", logger)
    if name not in _ENGINE_LOCKS:
        return
    _engine_timeout_streak[name] = _engine_timeout_streak.get(name, 0) + 1
    if _engine_timeout_streak[name] >= _MAX_ENGINE_TIMEOUT_STREAK:
        _engine_disabled.add(name)
        disabled_msg = (
            f"Движок {name} завис {_MAX_ENGINE_TIMEOUT_STREAK} раз подряд — "
            "отключён до конца задания, перезапустите backend"
        )
        logger.error(disabled_msg)
        if on_error:
            on_error(disabled_msg)


def _build_engine_calls(
    engines: Sequence[str],
    crops: List[np.ndarray],
    lang: str,
    latin_model_size: str,
    tesseract_lang: str,
) -> Dict[str, Tuple[Callable, tuple]]:
    """Собирает {имя_движка: (функция, аргументы)} только для выбранных движков."""
    calls: Dict[str, Tuple[Callable, tuple]] = {}
    if "paddle" in engines:
        if lang == "ru":
            calls["paddle"] = (recognize_paddle_batch, (crops,))
        else:
            calls["paddle"] = (recognize_paddle_latin_batch, (crops, latin_model_size))
    if "surya" in engines:
        calls["surya"] = (recognize_surya_batch, (crops,))
    if "tesseract" in engines:
        calls["tesseract"] = (recognize_tesseract_batch, (crops, tesseract_lang))
    return calls


def _detect_with_timeout(
    detector: Detector,
    numpy_image: np.ndarray,
    source_label: str,
    on_error: Optional[Callable[[str], None]],
) -> list:
    """detect() с таймаутом DETECTOR_CALL_TIMEOUT_SECONDS."""
    result = _run_engines_with_timeout(
        {"detector": (detector.detect, (numpy_image,))},
        DETECTOR_CALL_TIMEOUT_SECONDS,
        source_label,
        on_error=on_error,
        empty_result=[],
    )
    return result["detector"]  # type: ignore[return-value]


def _recognize_batch(
    crops: List[np.ndarray],
    cfg: _RunConfig,
    source_label: str,
    on_error: Optional[Callable[[str], None]],
) -> List[Dict[str, Tuple[str, float]]]:
    """Батч кропов → по строке {движок: (text, score)}."""
    calls = _build_engine_calls(
        cfg.engines, crops, cfg.lang, cfg.latin_model_size, cfg.tesseract_lang
    )
    empty = [EMPTY_RESULT] * len(crops)
    per_engine = _run_engines_with_timeout(
        calls,
        ENGINE_CALL_TIMEOUT_SECONDS * len(crops),
        f"{source_label} ({len(crops)} строк)",
        on_error=on_error,
        empty_result=empty,
    )
    rows: List[Dict[str, Tuple[str, float]]] = [{} for _ in crops]
    for name, results in per_engine.items():
        if not isinstance(results, list) or len(results) != len(crops):
            report_error(
                on_error, f"Движок {name} вернул некорректный батч: {source_label}", logger
            )
            results = empty
        for row, result in zip(rows, results, strict=True):
            row[name] = result
    return rows


def _write_voted_line(
    img_crop: np.ndarray,
    results: Dict[str, Tuple[str, float]],
    cfg: _RunConfig,
    source_label: str,
    writer: DatasetWriter,
    callbacks: _RunCallbacks,
) -> None:
    """Голосование по одной строке батча + запись кропа/строки/debug."""
    try:
        if cfg.detector_engine == "surya":
            multiline_engines = [name for name, (t, _) in results.items() if "\n" in t]
            if multiline_engines:
                report_error(
                    callbacks.on_error,
                    f"Похоже, детектор Surya объединил несколько строк в один бокс "
                    f"(перевод строки в ответе {', '.join(multiline_engines)}): "
                    f"{source_label} — строка пропущена",
                    logger,
                )
                return

        bucket, text, engine, diverged = vote(
            results, cfg.threshold, cfg.preferred_model, cfg.min_agree
        )
        writer.save_line(
            img_crop,
            bucket,
            text,
            diverged=diverged,
            on_line_done=callbacks.on_line_done,
            debug_record={
                "engine": engine,
                "diverged": diverged,
                "engines": {
                    name: {"text": t, "score": sc} for name, (t, sc) in results.items()
                },
            },
        )
    except Exception as e:
        report_error(
            callbacks.on_error, f"Ошибка распознавания строки в {source_label}: {e}", logger
        )


def _process_boxes(
    numpy_image: np.ndarray,
    boxes: Sequence,
    cfg: _RunConfig,
    source_label: str,
    writer: DatasetWriter,
    callbacks: _RunCallbacks,
) -> None:
    """Прогоняет обнаруженные детектором боксы через консенсус выбранных движков."""
    crops: List[np.ndarray] = []
    for box in boxes:
        try:
            crop = crop_by_polygon(numpy_image, box)
        except Exception as e:
            report_error(
                callbacks.on_error, f"Некорректный бокс детектора в {source_label}: {e}", logger
            )
            continue
        if is_big_enough(crop):
            crops.append(crop)

    for start in range(0, len(crops), RECOGNITION_BATCH_SIZE):
        if callbacks.cancelled():
            return
        batch = crops[start : start + RECOGNITION_BATCH_SIZE]
        rows = _recognize_batch(batch, cfg, source_label, callbacks.on_error)
        for img_crop, results in zip(batch, rows, strict=True):
            if callbacks.cancelled():
                return
            _write_voted_line(img_crop, results, cfg, source_label, writer, callbacks)


def _degraded_page(
    image: np.ndarray,
    degrade: Optional[page_degrade.DegradeOptions],
    rng: object,
    source_label: str,
    on_error: Optional[Callable[[str], None]],
) -> Optional[np.ndarray]:
    """Испорченная копия страницы или None (порча выключена, страница не выпала или сбой)."""
    if degrade is None or not degrade.enabled:
        return None
    try:
        return page_degrade.maybe_degrade_page(image, degrade, rng)  # type: ignore[arg-type]
    except page_degrade.GeometryChangedError:
        raise
    except Exception as e:  # noqa: BLE001 — внутренние сбои Augraphy/numba
        report_error(
            on_error,
            f"Порча страницы не удалась {source_label}, страница остаётся чистой: {e}",
            logger,
        )
        return None


def _page_uses_text_layer(
    page: pdfium.PdfPage, source_label: str, on_error: Optional[Callable[[str], None]]
) -> bool:
    """pdf_extract.page_text_layer_usable с логом решения."""
    try:
        usable = pdf_extract.page_text_layer_usable(page)
    except Exception as e:
        report_error(
            on_error,
            f"Ошибка чтения текстового слоя {source_label}, страница пойдёт в OCR: {e}",
            logger,
        )
        return False
    logger.info(f"{source_label}: {'текстовый слой' if usable else 'OCR'}")
    return usable


def _write_text_layer_page(
    page: pdfium.PdfPage,
    numpy_image: np.ndarray,
    source_label: str,
    cfg: _RunConfig,
    degrade_rng: object,
    writer: DatasetWriter,
    callbacks: _RunCallbacks,
) -> None:
    noisy_image = _degraded_page(
        numpy_image, cfg.degrade, degrade_rng, source_label, callbacks.on_error
    )
    try:
        image_height, image_width = numpy_image.shape[:2]
        boxes_text = pdf_extract.extract_page_text_boxes(page, image_width, image_height)
    except Exception as e:
        report_error(
            callbacks.on_error, f"Ошибка извлечения текстового слоя {source_label}: {e}", logger
        )
        return

    for box, text in boxes_text:
        try:
            img_crop = crop_by_polygon(numpy_image, box)
            if not is_big_enough(img_crop):
                continue
            degraded = None
            if noisy_image is not None and cfg.degrade is not None:
                noisy_crop = crop_by_polygon(noisy_image, box)
                degraded = page_degrade.choose_crop(img_crop, noisy_crop, cfg.degrade.min_contrast)
                if degraded:
                    img_crop = noisy_crop
            crop_relative, _ = writer.save_line(
                img_crop,
                "good",
                text,
                diverged=False,
                degraded=bool(degraded),
                on_line_done=callbacks.on_line_done,
            )
            if noisy_image is not None:
                writer.write_degrade(
                    {"crop": crop_relative, "source": source_label, "degraded": degraded}
                )
        except Exception as e:
            report_error(
                callbacks.on_error, f"Ошибка сохранения строки в {source_label}: {e}", logger
            )


def _process_pdf_page(
    page: pdfium.PdfPage,
    source_label: str,
    use_text_layer: bool,
    get_detector: Callable[[], Detector],
    cfg: _RunConfig,
    degrade_rng: object,
    writer: DatasetWriter,
    callbacks: _RunCallbacks,
) -> None:
    """Обрабатывает одну страницу PDF — текстовый слой либо OCR-консенсус растровой страницы."""
    try:
        numpy_image = pdf_extract.render_page(page)
    except Exception as e:
        report_error(callbacks.on_error, f"Ошибка рендеринга {source_label}: {e}", logger)
        return

    if use_text_layer:
        _write_text_layer_page(page, numpy_image, source_label, cfg, degrade_rng, writer, callbacks)
        return

    boxes = _detect_with_timeout(get_detector(), numpy_image, source_label, callbacks.on_error)
    _process_boxes(numpy_image, boxes, cfg, source_label, writer, callbacks)


def _process_pdf(
    file_path: str,
    get_detector: Callable[[], Detector],
    cfg: _RunConfig,
    writer: DatasetWriter,
    callbacks: _RunCallbacks,
) -> None:
    """Обрабатывает один PDF-файл постранично."""
    pdf_doc = pdfium.PdfDocument(file_path)
    try:
        for page_index in range(len(pdf_doc)):
            if callbacks.cancelled():
                break
            page = pdf_doc[page_index]
            source_label = f"{file_path} (страница {page_index + 1})"
            try:
                use_text_layer = cfg.extract_pdf_text_layer and _page_uses_text_layer(
                    page, source_label, callbacks.on_error
                )
                if not use_text_layer and not cfg.pdf_ocr_fallback:
                    logger.info(f"{source_label}: пропуск (OCR-fallback выключен)")
                    continue
                degrade_rng = (
                    page_degrade.page_seed(cfg.degrade, file_path, page_index)
                    if cfg.degrade is not None and cfg.degrade.enabled
                    else None
                )
                _process_pdf_page(
                    page,
                    source_label,
                    use_text_layer,
                    get_detector,
                    cfg,
                    degrade_rng,
                    writer,
                    callbacks,
                )
            finally:
                page.close()
    finally:
        pdf_doc.close()


def run(
    input_dir: str,
    output_dir: str,
    threshold: float,
    preferred_model: Optional[str] = None,
    lang: str = "ru",
    latin_model_size: str = DEFAULT_LATIN_MODEL_SIZE,
    extract_pdf_text_layer: bool = True,
    detector_engine: str = DEFAULT_DETECTOR_ENGINE,
    engines: Sequence[str] = DEFAULT_ENGINES,
    min_agree: int = DEFAULT_MIN_AGREE,
    on_found: Optional[Callable[[int], None]] = None,
    on_file_done: Optional[Callable[[], None]] = None,
    on_line_done: Optional[Callable[[str, bool], None]] = None,
    on_error: Optional[Callable[[str], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
    pdf_ocr_fallback: bool = True,
    append_crop_size: bool = False,
    normalize_labels: bool = False,
    alphabet: Optional[FrozenSet[str]] = None,
    degrade: Optional[page_degrade.DegradeOptions] = None,
) -> Tuple[int, int]:
    """Обрабатывает папку документов (изображения + PDF) через классический консенсус
    или извлечение текстового слоя PDF. Возвращает (good_count, review_count)."""
    os.makedirs(output_dir, exist_ok=True)
    reset_engine_guard()

    cfg = _RunConfig(
        threshold=threshold,
        preferred_model=preferred_model,
        lang=lang,
        latin_model_size=latin_model_size,
        tesseract_lang="rus" if lang == "ru" else "eng",
        engines=engines,
        min_agree=min_agree,
        detector_engine=detector_engine,
        extract_pdf_text_layer=extract_pdf_text_layer,
        pdf_ocr_fallback=pdf_ocr_fallback,
        degrade=degrade,
    )
    callbacks = _RunCallbacks(
        on_line_done=on_line_done, on_error=on_error, should_cancel=should_cancel
    )

    detector: Optional[Detector] = None

    def get_detector() -> Detector:
        nonlocal detector
        if detector is None:
            detector = Detector(engine=cfg.detector_engine, tesseract_lang=cfg.tesseract_lang)
        return detector

    matched_files, pdf_files = list_input_files(input_dir)
    if on_found:
        on_found(len(matched_files) + len(pdf_files))

    with DatasetWriter(
        output_dir,
        append_crop_size=append_crop_size,
        normalize_labels=normalize_labels,
        alphabet=alphabet,
        enable_degrade_log=bool(degrade is not None and degrade.enabled),
    ) as writer:
        for file_path in matched_files:
            if callbacks.cancelled():
                break
            try:
                numpy_image = load_rgb_image(file_path)
                boxes = _detect_with_timeout(get_detector(), numpy_image, file_path, on_error)
            except Exception as e:
                report_error(on_error, f"Ошибка обработки файла {file_path}: {e}", logger)
                if on_file_done:
                    on_file_done()
                continue
            _process_boxes(numpy_image, boxes, cfg, file_path, writer, callbacks)
            if on_file_done:
                on_file_done()

        for file_path in pdf_files:
            if callbacks.cancelled():
                break
            try:
                _process_pdf(file_path, get_detector, cfg, writer, callbacks)
            except Exception as e:
                report_error(on_error, f"Ошибка обработки файла {file_path}: {e}", logger)
            if on_file_done:
                on_file_done()

    return writer.good_count, writer.review_count
