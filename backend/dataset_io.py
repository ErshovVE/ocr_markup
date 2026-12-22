"""Общий ввод-вывод датасета для классического и VLM-пайплайнов.

Вынесено из backend/pipeline.py, чтобы backend/pipeline_vlm.py не импортировал
приватные символы и не дублировал открытие good.txt/needs_review.txt/debug.jsonl,
нумерацию кропов и загрузку изображений.
"""

from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
import contextlib
import json
import logging
import os
import re
from typing import Callable, Deque, FrozenSet, List, Optional, Tuple

import numpy as np
from PIL import Image

from backend.config import (
    CROP_FILENAME_DIGITS,
    CROP_SAVE_WORKERS,
    CROPS_PER_FOLDER,
    IMAGE_EXTENSIONS,
    PDF_EXTENSIONS,
)
from backend.labels import normalize_label, out_of_alphabet
from backend.vlm_geometry import clamped_bbox

MIN_CROP_PIX = 10

# Потолок против decompression-bomb для картинок из произвольного input_dir
# (глобально на процесс). За 2× порога — Image.DecompressionBombError, его
# ловят per-file try/except и рапортуют через on_error, не роняя job.
Image.MAX_IMAGE_PIXELS = 64_000_000

_CROP_FILENAME_RE = re.compile(r"^image_(\d+)\.webp$")
_CONTROL_WS_RE = re.compile(r"[\r\n\t]+")

logger = logging.getLogger(__name__)


def report_error(
    on_error: Optional[Callable[[str], None]], msg: str, log: Optional[logging.Logger] = None
) -> None:
    """Пишет предупреждение в лог и пробрасывает его в on_error трекера задания."""
    (log or logger).warning(msg)
    if on_error:
        on_error(msg)


def sanitize_tsv_text(text: str) -> str:
    """Убирает \\r/\\n/\\t из текста строки, чтобы не ломать TSV-формат."""
    if not text:
        return ""
    return _CONTROL_WS_RE.sub(" ", text).strip()


def crop_by_polygon(numpy_image: np.ndarray, poly: list) -> np.ndarray:
    """Кроп строки по bbox полигона, зажатому в границы картинки — общий для
    классического пути, текстового слоя PDF и VLM-пути (см.
    backend/vlm_geometry.py::clamped_bbox: все вершины, а не box[0]/box[2])."""
    height, width = numpy_image.shape[:2]
    x0, y0, x1, y1 = clamped_bbox(poly, width, height)
    return numpy_image[y0:y1, x0:x1]


def is_big_enough(crop: np.ndarray) -> bool:
    return crop.shape[0] > MIN_CROP_PIX and crop.shape[1] > MIN_CROP_PIX


def load_rgb_image(file_path: str) -> np.ndarray:
    """Читает изображение в RGB numpy-массив, гарантированно закрывая файловый дескриптор."""
    with Image.open(file_path) as image:
        return np.array(image.convert("RGB"))


def resume_img_count(output_dir: str) -> int:
    """Продолжает сквозную нумерацию кропов с прошлых запусков на этот
    output_dir вместо старта с 1 на каждый запуск."""
    crops_dir = os.path.join(output_dir, "crops")
    if not os.path.isdir(crops_dir):
        return 1
    max_count = 0
    with os.scandir(crops_dir) as folders:
        for folder_entry in folders:
            if not folder_entry.is_dir():
                continue
            max_count = max(max_count, _max_crop_index_in_dir(folder_entry.path))
    return max_count + 1


def _max_crop_index_in_dir(folder_path: str) -> int:
    max_count = 0
    with os.scandir(folder_path) as files:
        for file_entry in files:
            match = _CROP_FILENAME_RE.match(file_entry.name)
            if match:
                max_count = max(max_count, int(match.group(1)))
    return max_count


def crop_paths(img_count: int, output_dir: str) -> Tuple[str, str]:
    """Путь кропа по схеме CROPS_PER_FOLDER файлов на подпапку.
    Возвращает (относительный путь для TSV/JSONL, абсолютный путь на диске)."""
    folder = str(img_count // CROPS_PER_FOLDER)
    filename = f"image_{img_count:0{CROP_FILENAME_DIGITS}d}.webp"
    relative = f"crops/{folder}/{filename}"
    absolute = os.path.join(output_dir, "crops", folder, filename)
    return relative, absolute


# На чистых страницах lossless WebP компактнее lossy (~4.3 против 6–7 КБ) и не
# мылит мелкие буквы. На деградированных (Augraphy: зерно/шум бумаги) lossless
# раздувает кроп в 2–5 раз, поэтому для degraded=True используем lossy quality=90.
WEBP_DEGRADED_QUALITY = 90


def save_crop(img_crop: np.ndarray, absolute_path: str, *, degraded: bool = False) -> None:
    """Сохраняет кроп в WebP: чистый — lossless, деградированный — lossy quality=90."""
    os.makedirs(os.path.dirname(absolute_path), exist_ok=True)
    img = Image.fromarray(img_crop)
    if degraded:
        img.save(absolute_path, "WEBP", lossless=False, quality=WEBP_DEGRADED_QUALITY, method=4)
    else:
        img.save(absolute_path, "WEBP", lossless=True, quality=100)


def dataset_line(crop_relative: str, text: str, crop: np.ndarray, append_crop_size: bool) -> str:
    """Строка good.txt/needs_review.txt: "{кроп}\\t{текст}", при append_crop_size —
    ещё "\\t{w}\\t{h}". Переводы строк и табуляции в тексте заменяются на пробел."""
    safe_text = sanitize_tsv_text(text)
    if append_crop_size:
        height, width = crop.shape[:2]
        return f"{crop_relative}\t{safe_text}\t{width}\t{height}\n"
    return f"{crop_relative}\t{safe_text}\n"


def finalize_line(
    bucket: str, text: str, normalize_labels: bool, alphabet: Optional[FrozenSet[str]]
) -> Tuple[str, str]:
    """Итоговые (корзина, текст) строки датасета: санитизация TSV-символов,
    normalize_labels (backend/labels.py) и проверка по словарю alphabet."""
    text = sanitize_tsv_text(text)
    if normalize_labels:
        text = normalize_label(text)
    if alphabet is not None and bucket == "good" and out_of_alphabet(text, alphabet):
        bucket = "needs_review"
    return bucket, text


def _path_inside_root(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([root, os.path.realpath(path)]) == root
    except ValueError:
        return False


def list_input_files(input_dir: str) -> Tuple[List[str], List[str]]:
    """Входные документы папки (без рекурсии): (картинки, PDF), отсортированы по имени.

    Если задан OCR_DATA_ROOT, симлинки, указывающие за его пределы, пропускаются.
    """
    data_root = os.environ.get("OCR_DATA_ROOT")
    resolved_root = os.path.realpath(data_root) if data_root else None
    images: List[str] = []
    pdfs: List[str] = []
    with os.scandir(input_dir) as entries:
        for entry in entries:
            if not entry.is_file():
                continue
            if resolved_root and entry.is_symlink() and not _path_inside_root(
                entry.path, resolved_root
            ):
                logger.warning("Пропуск симлинка вне OCR_DATA_ROOT: %s", entry.path)
                continue
            ext = os.path.splitext(entry.name)[1].lower()
            if ext in IMAGE_EXTENSIONS:
                images.append(entry.path)
            elif ext in PDF_EXTENSIONS:
                pdfs.append(entry.path)
    return sorted(images), sorted(pdfs)


class DatasetWriter:
    """Контекстный менеджер записи good.txt, needs_review.txt, debug.jsonl и кропов."""

    def __init__(
        self,
        output_dir: str,
        *,
        append_crop_size: bool = False,
        normalize_labels: bool = False,
        alphabet: Optional[FrozenSet[str]] = None,
        enable_degrade_log: bool = False,
        crop_save_workers: int = CROP_SAVE_WORKERS,
    ) -> None:
        self.output_dir = output_dir
        self.append_crop_size = append_crop_size
        self.normalize_labels = normalize_labels
        self.alphabet = alphabet
        self.enable_degrade_log = enable_degrade_log
        self.crop_save_workers = max(1, int(crop_save_workers))
        self.good_count = 0
        self.review_count = 0
        self._img_count = resume_img_count(output_dir)
        self._stack = contextlib.ExitStack()
        self._good_file = None
        self._review_file = None
        self._debug_file = None
        self._degrade_file = None
        self._pool: Optional[ThreadPoolExecutor] = None
        self._pending: Deque[Future] = deque()
        self._max_pending = self.crop_save_workers * 8

    def __enter__(self) -> "DatasetWriter":
        os.makedirs(self.output_dir, exist_ok=True)
        self._good_file = self._stack.enter_context(
            open(os.path.join(self.output_dir, "good.txt"), "w", encoding="utf-8")
        )
        self._review_file = self._stack.enter_context(
            open(os.path.join(self.output_dir, "needs_review.txt"), "w", encoding="utf-8")
        )
        self._debug_file = self._stack.enter_context(
            open(os.path.join(self.output_dir, "debug.jsonl"), "w", encoding="utf-8")
        )
        if self.enable_degrade_log:
            self._degrade_file = self._stack.enter_context(
                open(os.path.join(self.output_dir, "degrade.jsonl"), "w", encoding="utf-8")
            )
        if self.crop_save_workers > 1:
            self._pool = ThreadPoolExecutor(
                max_workers=self.crop_save_workers, thread_name_prefix="crop-save"
            )
        return self

    def flush_crops(self) -> None:
        """Дожидается завершения всех отложенных записей кропов и пробрасывает первую ошибку."""
        first_error: Optional[BaseException] = None
        while self._pending:
            fut = self._pending.popleft()
            try:
                fut.result()
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        flush_error: Optional[BaseException] = None
        try:
            if self._pool is not None:
                try:
                    self.flush_crops()
                except BaseException as exc:
                    flush_error = exc
                finally:
                    self._pool.shutdown(wait=True)
                    self._pool = None
        finally:
            self._stack.close()
        if flush_error is not None and exc_type is None:
            raise flush_error

    def allocate_crop_path(self) -> Tuple[str, str]:
        paths = crop_paths(self._img_count, self.output_dir)
        self._img_count += 1
        return paths

    def write_line(self, bucket: str, crop_relative: str, text: str, crop: np.ndarray) -> str:
        """Пишет строку; возвращает итоговую корзину (alphabet может сменить её)."""
        bucket, text = finalize_line(bucket, text, self.normalize_labels, self.alphabet)
        target = self._good_file if bucket == "good" else self._review_file
        target.write(dataset_line(crop_relative, text, crop, self.append_crop_size))
        target.flush()
        if bucket == "good":
            self.good_count += 1
        else:
            self.review_count += 1
        return bucket

    def write_debug(self, record: dict) -> None:
        self._debug_file.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._debug_file.flush()

    def write_degrade(self, record: dict) -> None:
        if self._degrade_file is None:
            return
        self._degrade_file.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._degrade_file.flush()

    def save_line(
        self,
        img_crop: np.ndarray,
        bucket: str,
        text: str,
        *,
        diverged: bool = False,
        degraded: bool = False,
        on_line_done: Optional[Callable[[str, bool], None]] = None,
        debug_record: Optional[dict] = None,
    ) -> Tuple[str, str]:
        """Выделяет путь кропа, сохраняет WebP, пишет TSV/debug и уведомляет on_line_done.
        Возвращает (crop_relative, итоговый bucket)."""
        crop_relative, crop_absolute = self.allocate_crop_path()
        save_kwargs = {"degraded": True} if degraded else {}
        if self._pool is not None:
            # Backpressure: ограничиваем число кропов в очереди, чтобы не раздувать RAM.
            while len(self._pending) >= self._max_pending:
                self._pending.popleft().result()
            # copy() отвязывает кроп от буфера целой страницы (12+ МБ), позволяя GC сразу освободить её.
            self._pending.append(
                self._pool.submit(save_crop, img_crop.copy(), crop_absolute, **save_kwargs)
            )
        else:
            save_crop(img_crop, crop_absolute, **save_kwargs)
        final_bucket = self.write_line(bucket, crop_relative, text, img_crop)
        if on_line_done:
            on_line_done(final_bucket, diverged)
        if debug_record is not None:
            record = dict(debug_record)
            record["crop"] = crop_relative
            record["bucket"] = final_bucket
            self.write_debug(record)
        return crop_relative, final_bucket
