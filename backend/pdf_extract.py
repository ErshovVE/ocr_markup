"""Извлечение текстового слоя PDF без OCR через pypdfium2.

pypdfium2 — лёгкая самодостаточная библиотека (без скачиваемых моделей и
системных бинарников), поэтому в отличие от detector.py/recognizers.py этот
модуль полностью юнит-тестируется (см. backend/tests/test_pdf_extract.py и
docs/testing.md).
"""

import ctypes
import random
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import numpy as np
import pypdfium2 as pdfium

from backend import text_layer_quality

PDF_RENDER_DPI = 200
PDF_MAX_RENDER_PIXELS = 64_000_000
_CONTROL_WS_RE = re.compile(r"[\r\n\t]+")
# Поле вокруг рамки строки из текстового слоя, пиксели рендера: случайное для
# каждой стороны каждой строки (включительные диапазоны). Рамка слоя идёт
# впритык к буквам и чуть смещена относительно краски — без поля кроп срезал
# края глифов; случайное вместо фиксированного — чтобы датасет не приучал
# модель к одинаковым отступам.
TEXT_BOX_PAD_X_RANGE = (1, 3)  # слева и справа
TEXT_BOX_PAD_Y_RANGE = (0, 2)  # сверху и снизу
_RNG = random.Random()

# Параметры склейки раздробленных PDF text-объектов в визуальные строки
# (по мотивам ocr_library/document_processing/utils.py::merge_blocks, но в долях
# высоты строки — инвариантно к DPI и кеглю):
#   * _LINE_Y_OVERLAP_MIN — минимальная доля вертикального перекрытия для одной строки;
#   * _LINE_MAX_X_GAP_MULT — потолок горизонтального зазора при группировке в строку;
#   * _SPAN_MERGE_GAP_MULT — потолок зазора внутри строки (пробелы выравнивания по
#     ширине склеиваются, а колонки таблиц и двухколоночная вёрстка остаются отдельно);
#   * _SPAN_SPACE_GAP_MULT — зазор, выше которого между спанами без явного пробела
#     вставляется пробел (ниже — склейка вплотную: разрыв посреди слова / побуквенно);
#   * _MERGE_PASSES — число проходов для сильно раздробленных строк (как в ocr_library).
_LINE_Y_OVERLAP_MIN = 0.5
_LINE_MAX_X_GAP_MULT = 2.0
_SPAN_MERGE_GAP_MULT = 1.0
_SPAN_SPACE_GAP_MULT = 0.18
_MERGE_PASSES = 3

# Флаги шрифта PDF (FontDescriptor /Flags, ISO 32000-1 табл. 123), которые
# pdfium отдаёт через FPDFText_GetFontInfo.
_FONT_FLAG_ITALIC = 1 << 6
_FONT_FLAG_FORCE_BOLD = 1 << 18
# Жирность по имени: FPDFText_GetFontWeight на PDF из LibreOffice всегда 400
# даже для LiberationSans-Bold, так что имя — основной источник.
_BOLD_NAME = re.compile(r"bold|black|heavy|semibold|demi", re.IGNORECASE)
_ITALIC_NAME = re.compile(
    r"italic|oblique|(?:[-_]|bold|black|heavy|semibold|demi|light|medium|regular)it\b",
    re.IGNORECASE,
)
_SUBSET_PREFIX = re.compile(r"^[A-Z]{6}\+")


@dataclass
class TextStyle:
    """Оформление строки текстового слоя, как его видит pdfium."""

    font_name: str  # базовое имя шрифта без префикса подмножества (ABCDEF+)
    font_size: float  # кегль в пунктах с учётом матрицы текста
    bold: bool
    italic: bool


@dataclass
class TextLine:
    """Строка текстового слоя: рамка в пикселях рендера, текст и оформление."""

    box: List[List[float]]
    text: str
    style: TextStyle


def render_page(page: pdfium.PdfPage, dpi: int = PDF_RENDER_DPI) -> np.ndarray:
    """Рендерит страницу PDF в numpy-изображение (RGB) при заданном DPI"""
    scale = dpi / 72
    width, height = page.get_size()
    est_pixels = int(width * scale) * int(height * scale)
    if est_pixels > PDF_MAX_RENDER_PIXELS:
        raise ValueError(
            f"Страница PDF слишком велика для рендера ({est_pixels} px > {PDF_MAX_RENDER_PIXELS})"
        )
    bitmap = page.render(scale=scale)
    return np.array(bitmap.to_pil().convert("RGB"))


def _page_to_pixel(
    page: pdfium.PdfPage, x: float, y: float, width: int, height: int
) -> Tuple[int, int]:
    """Точка PDF user space → пиксель картинки render_page() размера width×height.

    Через pdfium FPDF_PageToDevice: он применяет ту же матрицу, что и рендер,
    включая /Rotate страницы. Прежнее ручное «x/page_width, page_height - y»
    не знало о повороте — на страницах с /Rotate 90/180/270 боксы уезжали
    в другое место листа (кроп не той области под текстом строки)."""
    device_x, device_y = ctypes.c_int(), ctypes.c_int()
    pdfium.raw.FPDF_PageToDevice(page.raw, 0, 0, width, height, 0, x, y, device_x, device_y)
    return device_x.value, device_y.value


def _pixel_rect(
    page: pdfium.PdfPage,
    left: float,
    bottom: float,
    right: float,
    top: float,
    width: int,
    height: int,
    pad: Tuple[int, int, int, int] = (0, 0, 0, 0),
) -> List[List[int]]:
    """Прямоугольник PDF user space → осевой прямоугольник в пикселях
    [[x0,y0],[x1,y0],[x1,y1],[x0,y1]] (углы после поворота нормализуются)."""
    corners = [
        _page_to_pixel(page, px, py, width, height)
        for px, py in ((left, bottom), (right, bottom), (right, top), (left, top))
    ]
    xs = [c[0] for c in corners]
    ys = [c[1] for c in corners]
    # pad = (слева, сверху, справа, снизу) в пикселях картинки, в её пределах.
    pad_left, pad_top, pad_right, pad_bottom = pad
    x0 = max(0, min(xs) - pad_left)
    y0 = max(0, min(ys) - pad_top)
    x1 = min(width, max(xs) + pad_right)
    y1 = min(height, max(ys) + pad_bottom)
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]


def _chars_by_text_object(textpage: pdfium.PdfTextPage) -> List[List[int]]:
    """Индексы символов страницы, сгруппированные по PDF text-объекту, которому
    их приписал сам pdfium (FPDFText_GetTextObject), в порядке первого символа.

    Раньше символ относили к объекту геометрически — центр его рамки внутри
    границ объекта. На сканах с невидимым слоем FineReader шрифты не встроены
    (TimesNewRoman, Tahoma), и без них в системе (slim Docker-образ) pdfium
    считает границы объекта по контурам глифов шрифта-замены — для кириллицы
    вырожденным: граница обрывалась на начале последней буквы, и строки
    теряли её в тексте и в кропе ("от 20 декабр")."""
    groups: Dict[int, List[int]] = {}
    for index in range(textpage.count_chars()):
        handle = pdfium.raw.FPDFText_GetTextObject(textpage.raw, index)
        key = ctypes.cast(handle, ctypes.c_void_p).value
        if key is not None:
            groups.setdefault(key, []).append(index)
    return list(groups.values())


def _restore_hyphens(text: str) -> str:
    """Мягкий перенос pdfium (text_layer_quality.SOFT_HYPHENS) -> видимый дефис:
    на скане в конце строки напечатан обычный знак переноса, подпись к кропу
    должна с ним совпадать."""
    for char in text_layer_quality.SOFT_HYPHENS:
        text = text.replace(char, "-")
    return text


def _random_pad(rng: random.Random) -> Tuple[int, int, int, int]:
    """(слева, сверху, справа, снизу) из TEXT_BOX_PAD_X_RANGE/TEXT_BOX_PAD_Y_RANGE."""
    return (
        rng.randint(*TEXT_BOX_PAD_X_RANGE),
        rng.randint(*TEXT_BOX_PAD_Y_RANGE),
        rng.randint(*TEXT_BOX_PAD_X_RANGE),
        rng.randint(*TEXT_BOX_PAD_Y_RANGE),
    )


def _char_style(textpage: pdfium.PdfTextPage, index: int) -> TextStyle:
    """Оформление символа index. У PDF text-объекта один шрифт и кегль,
    поэтому стиль первого непробельного символа — стиль всей строки."""
    flags = ctypes.c_int()
    size = pdfium.raw.FPDFText_GetFontInfo(textpage.raw, index, None, 0, ctypes.byref(flags))
    buffer = ctypes.create_string_buffer(max(size, 1))
    pdfium.raw.FPDFText_GetFontInfo(textpage.raw, index, buffer, size, ctypes.byref(flags))
    name = _SUBSET_PREFIX.sub("", buffer.value.decode("utf-8", "replace"))
    weight = pdfium.raw.FPDFText_GetFontWeight(textpage.raw, index)
    font_size = round(pdfium.raw.FPDFText_GetFontSize(textpage.raw, index), 2)
    if font_size <= 2.0:
        # Часть PDF задаёт Tf=1.0 и масштабирует текст через CTM; если фактическая
        # высота рамки символа в pt заметно больше, берём её как оценку кегля.
        char_box = textpage.get_charbox(index, loose=True)
        box_h = round(abs(char_box[3] - char_box[1]), 2)
        if box_h > 4.0:
            font_size = box_h
    return TextStyle(
        font_name=name,
        font_size=font_size,
        bold=bool(_BOLD_NAME.search(name))
        or weight >= 600
        or bool(flags.value & _FONT_FLAG_FORCE_BOLD),
        italic=bool(_ITALIC_NAME.search(name)) or bool(flags.value & _FONT_FLAG_ITALIC),
    )


@dataclass
class _RawSpan:
    """Один непустой PDF text-объект до склейки в визуальную строку и без pad."""

    x0: int
    y0: int
    x1: int
    y1: int
    text: str  # сырой текст с восстановленными дефисами (до .strip(), пробелы сохранены)
    first_char: int
    last_char: int
    style: TextStyle
    char_count: int


def _merge_blocks_pass(
    spans: List[_RawSpan],
    textpage: pdfium.PdfTextPage,
    merge_gap_mult: float = _SPAN_MERGE_GAP_MULT,
) -> List[_RawSpan]:
    """Один проход склейки соседних спанов в визуальные строки
    (адаптация ocr_library/document_processing/utils.py::merge_blocks)."""
    if len(spans) <= 1:
        return spans

    # 1. Группировка последовательных спанов в строки с сохранением исходного порядка.
    lines: List[List[_RawSpan]] = []
    current_line: List[_RawSpan] = [spans[0]]
    for span in spans[1:]:
        prev = current_line[-1]
        ph = max(1, prev.y1 - prev.y0)
        ch = max(1, span.y1 - span.y0)
        min_h = min(ph, ch)
        v_overlap = max(0, min(prev.y1, span.y1) - max(prev.y0, span.y0)) / min_h
        v_near = abs(span.y0 - prev.y0) <= 0.4 * min_h and abs(span.y1 - prev.y1) <= 0.4 * min_h
        h_dist = span.x0 - prev.x1
        same_line = (v_overlap > _LINE_Y_OVERLAP_MIN or v_near) and (
            -min_h <= h_dist <= min_h * _LINE_MAX_X_GAP_MULT
        )
        if same_line:
            current_line.append(span)
        else:
            lines.append(current_line)
            current_line = [span]
    lines.append(current_line)

    # 2. Внутри каждой строки сортировка по x0 и объединение близких спанов.
    merged: List[_RawSpan] = []
    for line in lines:
        line.sort(key=lambda s: (s.x0, s.first_char))
        groups: List[List[_RawSpan]] = [[line[0]]]
        for span in line[1:]:
            last = groups[-1][-1]
            min_h = min(max(1, last.y1 - last.y0), max(1, span.y1 - span.y0))
            gap = span.x0 - last.x1
            if gap <= merge_gap_mult * min_h or (
                last.text.endswith(" ") and gap <= min_h * _LINE_MAX_X_GAP_MULT
            ):
                groups[-1].append(span)
            else:
                groups.append([span])

        for group in groups:
            if len(group) == 1:
                merged.append(group[0])
                continue
            parts: List[str] = [group[0].text]
            for prev, nxt in zip(group, group[1:], strict=False):
                min_h = min(max(1, prev.y1 - prev.y0), max(1, nxt.y1 - nxt.y0))
                gap = nxt.x0 - prev.x1
                has_space = parts[-1].endswith(" ") or nxt.text.startswith(" ")
                if not has_space:
                    between = ""
                    if nxt.first_char > prev.last_char + 1:
                        between = (
                            textpage.get_text_range(
                                prev.last_char + 1, nxt.first_char - prev.last_char - 1
                            )
                            or ""
                        )
                    if any(ch.isspace() for ch in between) or gap > _SPAN_SPACE_GAP_MULT * min_h:
                        parts.append(" ")
                parts.append(nxt.text)

            dominant = max(group, key=lambda s: s.char_count)
            merged.append(
                _RawSpan(
                    x0=min(s.x0 for s in group),
                    y0=min(s.y0 for s in group),
                    x1=max(s.x1 for s in group),
                    y1=max(s.y1 for s in group),
                    text="".join(parts),
                    first_char=group[0].first_char,
                    last_char=group[-1].last_char,
                    style=dominant.style,
                    char_count=sum(s.char_count for s in group),
                )
            )
    return merged


def _pad_box(
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    width: int,
    height: int,
    pad: Tuple[int, int, int, int],
) -> List[List[int]]:
    pad_left, pad_top, pad_right, pad_bottom = pad
    px0 = max(0, x0 - pad_left)
    py0 = max(0, y0 - pad_top)
    px1 = min(width, x1 + pad_right)
    py1 = min(height, y1 + pad_bottom)
    return [[px0, py0], [px1, py0], [px1, py1], [px0, py1]]


def extract_page_text_lines(
    page: pdfium.PdfPage,
    image_width: int,
    image_height: int,
    rng: Optional[random.Random] = None,
    merge_lines: bool = True,
) -> List[TextLine]:
    """Строки текстового слоя страницы вместе с оформлением (шрифт, кегль,
    жирный, курсив) — для генераторов датасета, которым нужно знать, каким
    шрифтом напечатан каждый кроп (балансировка по шрифтам/кеглям/стилям).

    При merge_lines=True (по умолчанию) соседние PDF text-объекты на одной
    визуальной строке склеиваются (как merge_blocks в ocr_library), чтобы
    born-digital PDF из Word/InDesign не резались на отдельные слова и буквы.
    Колонки таблиц и многоколоночная вёрстка при этом остаются раздельными.

    Рамки и тексты — те же, что у extract_page_text_boxes (она построена на
    этой функции), с тем же порядком обращений к rng."""
    textpage = page.get_textpage()
    try:
        spans: List[_RawSpan] = []
        for indices in _chars_by_text_object(textpage):
            chars = [textpage.get_text_range(i, 1) for i in indices]
            raw_text = _CONTROL_WS_RE.sub(" ", _restore_hyphens("".join(chars)))
            if not raw_text.strip():
                continue

            # loose=True: рамка по ширине символа и высоте шрифта из самого PDF,
            # а не по контурам глифа — не зависит от наличия шрифта в системе.
            # Пробелы/переводы строк в рамку не входят (у них нулевая высота).
            ink = [i for i, char in zip(indices, chars, strict=True) if char.strip()]
            boxes = [textpage.get_charbox(i, loose=True) for i in ink]
            rect = _pixel_rect(
                page,
                min(b[0] for b in boxes),
                min(b[1] for b in boxes),
                max(b[2] for b in boxes),
                max(b[3] for b in boxes),
                image_width,
                image_height,
                pad=(0, 0, 0, 0),
            )
            spans.append(
                _RawSpan(
                    x0=rect[0][0],
                    y0=rect[0][1],
                    x1=rect[2][0],
                    y1=rect[2][1],
                    text=raw_text,
                    first_char=ink[0],
                    last_char=ink[-1],
                    style=_char_style(textpage, ink[0]),
                    char_count=len(ink),
                )
            )

        if merge_lines and len(spans) > 1:
            for _ in range(_MERGE_PASSES):
                merged = _merge_blocks_pass(spans, textpage)
                if len(merged) == len(spans):
                    break
                spans = merged

        pad_rng = rng or _RNG
        result: List[TextLine] = []
        for span in spans:
            text = span.text.strip()
            if not text:
                continue
            rect = _pad_box(
                span.x0,
                span.y0,
                span.x1,
                span.y1,
                image_width,
                image_height,
                _random_pad(pad_rng),
            )
            result.append(TextLine(box=rect, text=text, style=span.style))

        return result
    finally:
        textpage.close()


def extract_page_text_boxes(
    page: pdfium.PdfPage,
    image_width: int,
    image_height: int,
    rng: Optional[random.Random] = None,
    merge_lines: bool = True,
) -> List[Tuple[List[List[float]], str]]:
    """Извлекает текстовые боксы страницы PDF из текстового слоя (без OCR).

    Группировка — по PDF text-объектам с последующей склейкой соседних
    объектов на одной визуальной строке (merge_lines=True, по мотивам
    ocr_library::merge_blocks). Колонки таблиц с большим горизонтальным зазором
    остаются отдельными боксами.

    Возвращает список (box, text), box — [[x0,y0],[x1,y0],[x1,y1],[x0,y1]]
    в пиксельных координатах изображения, отрендеренного через render_page()
    ДЛЯ ЭТОЙ ЖЕ страницы этим же image_width/image_height (координаты зависят
    от масштаба рендера; поворот страницы учитывается, см. _page_to_pixel).
    К рамке добавляется случайное поле (TEXT_BOX_PAD_X_RANGE по горизонтали,
    TEXT_BOX_PAD_Y_RANGE по вертикали, независимо для каждой стороны); rng —
    источник случайности (по умолчанию общий модульный, в тестах — с seed).
    Оформление строк — extract_page_text_lines.
    """
    return [
        (line.box, line.text)
        for line in extract_page_text_lines(
            page, image_width, image_height, rng, merge_lines=merge_lines
        )
    ]


def page_words(page: pdfium.PdfPage) -> List[str]:
    """Слова текстового слоя страницы (для оценки качества, без координат)"""
    textpage = page.get_textpage()
    try:
        return textpage.get_text_bounded().split()
    finally:
        textpage.close()


def page_text_layer_usable(page: pdfium.PdfPage) -> bool:
    """Решение "текстовый слой вместо OCR" для одной страницы.

    Слой сканов — чужое OCR (сканер, FineReader), на машинописи и плохих
    сканах он с ошибками. Страница берётся из слоя, только если текст есть и
    его качество не ниже text_layer_quality.PAGE_MIN_QUALITY; иначе она идёт
    через OCR-консенсус, как растровая. Решение постраничное: в одном
    документе чистые страницы берутся из слоя, а титул, таблицы и страницы с
    плохим слоем — распознаются."""
    return text_layer_quality.page_is_usable(page_words(page))
