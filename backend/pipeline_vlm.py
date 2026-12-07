"""VLM-путь авторазметки: страница целиком → HTTP к VLM → боксы+текст.

Отдельный от backend/pipeline.py модуль: страница → один forward VLM → парсер →
IoU-группировка нескольких моделей. Общий ввод-вывод датасета (good.txt,
needs_review.txt, debug.jsonl, сквозная нумерация кропов) вынесен в
backend/dataset_io.py.

Порядок обхода — «модель за моделью» (см. run()): все модели обслуживает один
llama-server, который держит в памяти не больше одной модели (--models-max 1,
CPU без GPU). Результаты ранних моделей копятся в памяти (только боксы+текст),
последняя модель пишет строки сразу.
"""

import logging
import os
from typing import Callable, Dict, FrozenSet, Iterator, List, Optional, Tuple

import numpy as np
import pypdfium2 as pdfium
from PIL import Image

from backend import pdf_extract, vlm_adapters, vlm_client, vlm_consensus, vlm_layout
from backend.config import (
    DEFAULT_IOU_THRESHOLD,
    DEFAULT_VLM_MIN_AGREE,
    DETECTOR_CALL_TIMEOUT_SECONDS,
    VLM_ENGINE_META,
    VLM_MAX_IMAGE_SIDE,
)
from backend.dataset_io import (
    DatasetWriter,
    crop_by_polygon,
    is_big_enough,
    list_input_files,
    load_rgb_image,
    report_error,
)
from backend.pipeline import _run_engines_with_timeout, reset_engine_guard
from backend.vlm_geometry import BBox, bbox_iou, polygon_bbox, scale_polygon

logger = logging.getLogger(__name__)

PageLines = Dict[str, List[Tuple[list, str]]]
PageKey = Tuple[str, int]
ResolvedGroup = Tuple[Dict, Tuple[str, str, str, bool]]


def _cancelled(should_cancel: Optional[Callable[[], bool]]) -> bool:
    return bool(should_cancel and should_cancel())


class _PageSpace:
    """Оригинал страницы + уменьшенная копия для моделей и масштаб между ними."""

    def __init__(self, original: np.ndarray):
        self.original = original
        self.page = vlm_client.downscale_page(original)
        self.sx = original.shape[1] / self.page.shape[1]
        self.sy = original.shape[0] / self.page.shape[0]

    def to_original(self, poly: list) -> list:
        return scale_polygon(poly, self.sx, self.sy)

    def to_page(self, poly: list) -> list:
        return scale_polygon(poly, 1 / self.sx, 1 / self.sy)

    def crop(self, page_poly: list) -> np.ndarray:
        """Кроп в полном разрешении по боксу в координатах уменьшенной страницы."""
        return crop_by_polygon(self.original, self.to_original(page_poly))


def _layout_boxes_with_timeout(
    image: np.ndarray, source_label: str, on_error: Optional[Callable[[str], None]]
) -> Tuple[list, Optional[str]]:
    """vlm_layout.region_boxes с таймаутом DETECTOR_CALL_TIMEOUT_SECONDS и возвратом ошибки."""
    error_holder: List[str] = []

    def _call() -> list:
        try:
            return vlm_layout.region_boxes(image)
        except Exception as e:  # noqa: BLE001 — детектор свои исключения не гасит
            error_holder.append(f"ошибка layout-детектора: {e}")
            logger.warning("Ошибка layout-детекции %s: %s", source_label, e)
            return []

    result = _run_engines_with_timeout(
        {"detector": (_call, ())},
        DETECTOR_CALL_TIMEOUT_SECONDS,
        source_label,
        on_error=on_error,
        empty_result=[],
    )
    boxes = result["detector"]
    return (boxes if isinstance(boxes, list) else []), (error_holder[0] if error_holder else None)


def _engine_lines(
    engine: str,
    space: _PageSpace,
    source_label: str,
    on_error: Optional[Callable[[str], None]],
    should_cancel: Optional[Callable[[], bool]],
) -> Optional[List[Tuple[list, str]]]:
    """Один VLM-движок по странице → [(полигон в координатах space.page, текст)]
    или None, если движок ничего не отдал."""
    strategy = VLM_ENGINE_META[engine]["box_strategy"]

    if strategy == "layout":
        region_boxes, detect_err = _layout_boxes_with_timeout(
            space.original, source_label, on_error
        )
        lines: List[Tuple[list, str]] = []
        reasons: List[str] = [detect_err] if detect_err else []
        for poly in region_boxes:
            if _cancelled(should_cancel):
                return lines or None
            crop = crop_by_polygon(space.original, poly)
            if not is_big_enough(crop):
                continue
            raw, reason = vlm_client.chat_with_reason(engine, vlm_adapters.PROMPTS[engine], crop)
            if reason:
                reasons.append(reason)
            text = " ".join(vlm_adapters.parse_region_text(raw))
            if text.strip():
                lines.append((space.to_page(poly), text))
        if not lines:
            if on_error and not _cancelled(should_cancel):
                on_error(f"{engine}: {_empty_reason(reasons)} — {source_label}")
            return None
        return lines

    height, width = space.page.shape[:2]
    image = _native_model_input(engine, space.page)
    raw, reason = vlm_client.chat_with_reason(engine, vlm_adapters.PROMPTS[engine], image)
    lines = vlm_adapters.parse(engine, raw, width, height)
    if not lines:
        if on_error:
            on_error(f"{engine}: {_empty_reason([reason] if reason else [])} — {source_label}")
        return None
    return lines


def _empty_reason(reasons: List[str]) -> str:
    """Почему движок не дал строк: причина ошибки клиента/детектора или пустой ответ."""
    if reasons:
        return f"ошибка запроса ({', '.join(sorted(set(reasons)))})"
    return "нет строк в ответе модели"


def _native_model_input(engine: str, page: np.ndarray) -> np.ndarray:
    """Картинка для native-движка (официальный апскейл ×2 для PaddleOCR-VL Spotting)."""
    threshold = VLM_ENGINE_META[engine].get("upscale_below")
    height, width = page.shape[:2]
    if not threshold or width >= threshold or height >= threshold:
        return page
    scale = min(2.0, VLM_MAX_IMAGE_SIDE / max(width, height))
    if scale <= 1.0:
        return page
    size = (max(1, round(width * scale)), max(1, round(height * scale)))
    return np.array(Image.fromarray(page).resize(size, Image.Resampling.LANCZOS))


def _safe_engine_lines(
    engine: str,
    space: _PageSpace,
    source_label: str,
    on_error: Optional[Callable[[str], None]],
    should_cancel: Optional[Callable[[], bool]],
) -> Optional[List[Tuple[list, str]]]:
    """_engine_lines, где исключение движка не валит страницу."""
    if _cancelled(should_cancel):
        return None
    try:
        return _engine_lines(engine, space, source_label, on_error, should_cancel)
    except Exception as e:  # noqa: BLE001 — движок не валит страницу
        report_error(on_error, f"{engine}: ошибка обработки — {source_label}: {e}", logger)
        return None


def _dedup_groups(groups: List[Dict], vlm_min_agree: int) -> List[ResolvedGroup]:
    """Убирает дубликаты строк внутри страницы и возвращает пары (group, resolved),
    чтобы не вызывать vlm_consensus.resolve() повторно в _write_page."""
    kept: List[ResolvedGroup] = []
    seen: List[Tuple[BBox, str]] = []
    for group in groups:
        resolved = vlm_consensus.resolve(group, vlm_min_agree)
        text = resolved[1]
        bbox = polygon_bbox(group["poly"])
        if text and any(
            text == prev_text and bbox_iou(bbox, prev_bbox) > 0 for prev_bbox, prev_text in seen
        ):
            continue
        kept.append((group, resolved))
        if text:
            seen.append((bbox, text))
    return kept


def _write_page(
    space: _PageSpace,
    source_label: str,
    page_lines: PageLines,
    vlm_min_agree: int,
    iou_threshold: float,
    writer: DatasetWriter,
    on_line_done: Optional[Callable[[str, bool], None]],
    on_error: Optional[Callable[[str], None]],
) -> None:
    """Сводит строки всех моделей одной страницы (IoU-группировка + голосование) и пишет их."""
    if not page_lines:
        return
    try:
        groups = vlm_consensus.group_by_iou(page_lines, iou_threshold)
        resolved_groups = _dedup_groups(groups, vlm_min_agree)
    except Exception as e:  # noqa: BLE001
        report_error(on_error, f"Ошибка сведения строк в {source_label}: {e}", logger)
        return

    for group, (bucket, text, engine, diverged) in resolved_groups:
        try:
            crop = space.crop(group["poly"])
            if not is_big_enough(crop):
                continue
            writer.save_line(
                crop,
                bucket,
                text,
                diverged=diverged,
                on_line_done=on_line_done,
                debug_record={
                    "engine": engine,
                    "diverged": diverged,
                    "engines": {
                        eng: {"text": t, "score": 1.0} for eng, t in group["texts"].items()
                    },
                },
            )
        except Exception as e:  # noqa: BLE001 — строка не валит job
            report_error(on_error, f"Ошибка записи строки в {source_label}: {e}", logger)


def _iter_pages(
    file_path: str, on_error: Optional[Callable[[str], None]]
) -> Iterator[Tuple[int, str, np.ndarray]]:
    """(индекс страницы, подпись для сообщений, картинка RGB) страниц файла."""
    if not file_path.lower().endswith(".pdf"):
        try:
            image = load_rgb_image(file_path)
        except Exception as e:  # noqa: BLE001
            report_error(on_error, f"Ошибка обработки файла {file_path}: {e}", logger)
            return
        yield 0, file_path, image
        return

    try:
        pdf_doc = pdfium.PdfDocument(file_path)
    except Exception as e:  # noqa: BLE001
        report_error(on_error, f"Ошибка обработки файла {file_path}: {e}", logger)
        return
    try:
        for page_index in range(len(pdf_doc)):
            source_label = f"{file_path} (страница {page_index + 1})"
            page = pdf_doc[page_index]
            try:
                image = pdf_extract.render_page(page)
            except Exception as e:  # noqa: BLE001
                report_error(on_error, f"Ошибка рендеринга {source_label}: {e}", logger)
                continue
            finally:
                page.close()
            yield page_index, source_label, image
    finally:
        pdf_doc.close()


def _collect_engine_pass(
    engine: str,
    files: List[str],
    collected: Dict[PageKey, PageLines],
    on_error: Optional[Callable[[str], None]],
    should_cancel: Optional[Callable[[], bool]],
) -> None:
    """Проход одной (не последней) модели по всем страницам."""
    for file_path in files:
        if _cancelled(should_cancel):
            return
        for page_index, source_label, image in _iter_pages(file_path, None):
            if _cancelled(should_cancel):
                return
            lines = _safe_engine_lines(
                engine, _PageSpace(image), source_label, on_error, should_cancel
            )
            if lines:
                collected.setdefault((file_path, page_index), {})[engine] = lines


def run(
    input_dir: str,
    output_dir: str,
    *,
    vlm_engines: Optional[List[str]] = None,
    vlm_min_agree: int = DEFAULT_VLM_MIN_AGREE,
    iou_threshold: float = DEFAULT_IOU_THRESHOLD,
    on_found: Optional[Callable[[int], None]] = None,
    on_file_done: Optional[Callable[[], None]] = None,
    on_line_done: Optional[Callable[[str, bool], None]] = None,
    on_error: Optional[Callable[[str], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
    append_crop_size: bool = False,
    normalize_labels: bool = False,
    alphabet: Optional[FrozenSet[str]] = None,
) -> Tuple[int, int]:
    """Обрабатывает папку документов через одну или несколько VLM."""
    if not vlm_engines:
        raise ValueError("vlm_engines должен быть непустым подмножеством VLM_ENGINES")

    os.makedirs(output_dir, exist_ok=True)
    reset_engine_guard()

    matched_files, pdf_files = list_input_files(input_dir)
    files = matched_files + pdf_files
    if on_found:
        on_found(len(files))

    with DatasetWriter(
        output_dir,
        append_crop_size=append_crop_size,
        normalize_labels=normalize_labels,
        alphabet=alphabet,
    ) as writer:
        collected: Dict[PageKey, PageLines] = {}
        for engine in vlm_engines[:-1]:
            _collect_engine_pass(engine, files, collected, on_error, should_cancel)

        final_engine = vlm_engines[-1]
        for file_path in files:
            pending_pages = {page for path, page in collected if path == file_path}
            if _cancelled(should_cancel) and not pending_pages:
                continue
            for page_index, source_label, image in _iter_pages(file_path, on_error):
                stopping = _cancelled(should_cancel)
                if stopping and page_index not in pending_pages:
                    continue
                space = _PageSpace(image)
                page_lines = collected.pop((file_path, page_index), {})
                if not stopping:
                    lines = _safe_engine_lines(
                        final_engine, space, source_label, on_error, should_cancel
                    )
                    if lines:
                        page_lines[final_engine] = lines
                ordered = {e: page_lines[e] for e in vlm_engines if e in page_lines}
                _write_page(
                    space,
                    source_label,
                    ordered,
                    vlm_min_agree,
                    iou_threshold,
                    writer,
                    on_line_done,
                    on_error,
                )
            if on_file_done:
                on_file_done()

    return writer.good_count, writer.review_count
