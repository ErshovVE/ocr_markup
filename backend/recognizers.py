import logging
import threading
from typing import Any, Callable, Dict, List, Tuple

from backend.config import resolve_tesseract

LATIN_MODEL_SIZES = ("tiny", "small", "medium")
DEFAULT_LATIN_MODEL_SIZE = "small"
EMPTY_RESULT: Tuple[str, float] = ("", 0.0)

logger = logging.getLogger(__name__)


class _Engines:
    """Ленивый потокобезопасный холдер тяжёлых моделей распознавания (Paddle, Surya)"""

    _paddle_cyrillic = None
    _paddle_latin: Dict[str, Any] = {}
    _foundation_predictor = None
    _recognition_predictor = None
    _lock = threading.Lock()

    @classmethod
    def paddle_cyrillic(cls) -> Any:
        if cls._paddle_cyrillic is None:
            with cls._lock:
                if cls._paddle_cyrillic is None:
                    from paddleocr import TextRecognition

                    cls._paddle_cyrillic = TextRecognition(
                        model_name="cyrillic_PP-OCRv5_mobile_rec", enable_mkldnn=False
                    )
        return cls._paddle_cyrillic

    @classmethod
    def paddle_latin(cls, model_size: str = DEFAULT_LATIN_MODEL_SIZE) -> Any:
        if model_size not in LATIN_MODEL_SIZES:
            raise ValueError(f"Неизвестный размер модели PP-OCRv6: {model_size}")
        if model_size not in cls._paddle_latin:
            with cls._lock:
                if model_size not in cls._paddle_latin:
                    from paddleocr import TextRecognition

                    cls._paddle_latin[model_size] = TextRecognition(
                        model_name=f"PP-OCRv6_{model_size}_rec", enable_mkldnn=False
                    )
        return cls._paddle_latin[model_size]

    @classmethod
    def surya_recognition(cls) -> Any:
        if cls._recognition_predictor is None:
            with cls._lock:
                if cls._recognition_predictor is None:
                    from surya.foundation import FoundationPredictor
                    from surya.recognition import RecognitionPredictor

                    cls._foundation_predictor = FoundationPredictor()
                    cls._recognition_predictor = RecognitionPredictor(cls._foundation_predictor)
        return cls._recognition_predictor


def _run_paddle_batch(
    get_predictor: Callable[[], Any], crops: List, label: str
) -> List[Tuple[str, float]]:
    """Один predict() на все кропы страницы — порядок результатов = порядок
    кропов. Ошибка загрузки/инференса модели → пустой результат для всех строк батча."""
    try:
        predictor = get_predictor()
        results = list(predictor.predict(crops, batch_size=len(crops)))
        if len(results) != len(crops):
            raise RuntimeError(f"ожидалось {len(crops)} результатов, получено {len(results)}")
        return [(r["rec_text"], float(r["rec_score"])) for r in results]
    except Exception as e:
        logger.warning(f"Ошибка {label}: {e}")
        return [EMPTY_RESULT] * len(crops)


def recognize_paddle_batch(crops: List) -> List[Tuple[str, float]]:
    """Распознавание русского/кириллического текста через PaddleOCR
    (cyrillic_PP-OCRv5_mobile_rec) — батчем по кропам строк."""
    return _run_paddle_batch(_Engines.paddle_cyrillic, crops, "PaddleOCR")


def recognize_paddle_latin_batch(
    crops: List, model_size: str = DEFAULT_LATIN_MODEL_SIZE
) -> List[Tuple[str, float]]:
    """Распознавание латиницы через PaddleOCR PP-OCRv6 — батчем.

    Опциональный движок для не-русского текста."""
    return _run_paddle_batch(
        lambda: _Engines.paddle_latin(model_size), crops, "PaddleOCR PP-OCRv6"
    )


def recognize_surya_batch(crops: List) -> List[Tuple[str, float]]:
    """Распознавание через Surya — только распознавание (детекцию Surya здесь
    не запускает), одним вызовом на все кропы страницы.

    Раньше на каждую строку в Surya уходила вся страница + один бокс, и она
    заново готовила страницу ради одной строки. Теперь — те же кропы, что у
    Paddle/Tesseract: каждый кроп — отдельная картинка с одним боксом во весь
    кроп."""
    try:
        from PIL import Image

        images = [Image.fromarray(crop) for crop in crops]
        bboxes = [[[0, 0, image.width, image.height]] for image in images]
        predictions = _Engines.surya_recognition()(images, bboxes=bboxes)
        results = []
        for prediction in predictions:
            lines = prediction.text_lines
            results.append((lines[0].text, float(lines[0].confidence)) if lines else EMPTY_RESULT)
        if len(results) != len(crops):
            raise RuntimeError(f"ожидалось {len(crops)} результатов, получено {len(results)}")
        return results
    except Exception as e:
        logger.warning(f"Ошибка Surya: {e}")
        return [EMPTY_RESULT] * len(crops)


def recognize_tesseract_batch(crops: List, lang: str = "rus") -> List[Tuple[str, float]]:
    """Tesseract батчинга не умеет (один вызов бинарника на картинку) — по
    кропу подряд, но в одном потоке движка, параллельно Paddle/Surya."""
    return [recognize_tesseract(crop, lang) for crop in crops]


def recognize_tesseract(crop: Any, lang: str = "rus") -> Tuple[str, float]:
    """Распознавание текста через Tesseract

    crop — уже вырезанная одна строка текста (см. backend/pipeline.py::
    _process_boxes, боксы приходят от отдельного построчного детектора).
    Дефолтный PSM Тессеракта (3 — авто-разметка целой страницы) на таких
    маленьких однострочных кропах часто не находит вообще ничего (даже на
    чистом чётком тексте) — он заново пытается сегментировать кроп на
    блоки/строки, а сегментировать там уже нечего.
    "--psm 7" ("считать изображение одной строкой текста") пропускает эту
    повторную сегментацию и распознаёт напрямую — здесь она уместна именно
    потому, что кроп уже гарантированно одна строка.
    """
    try:
        import pytesseract
        from pytesseract import Output

        cmd = resolve_tesseract()
        if cmd:
            pytesseract.pytesseract.tesseract_cmd = cmd
        data = pytesseract.image_to_data(crop, lang=lang, config="--psm 7", output_type=Output.DICT)
        # float(c): часть сборок Tesseract отдаёт conf строкой вида
        # "95.23", и голый int() на ней кидает ValueError (движок молча даёт
        # пусто из-за внешнего try/except).
        words = [
            (w, float(c))
            for w, c in zip(data["text"], data["conf"], strict=False)
            if float(c) != -1 and w.strip()
        ]
        if not words:
            return EMPTY_RESULT
        text = " ".join(w for w, _ in words)
        avg_conf = sum(c for _, c in words) / len(words) / 100.0
        return text, avg_conf
    except Exception as e:
        logger.warning(f"Ошибка Tesseract: {e}")
        return EMPTY_RESULT
