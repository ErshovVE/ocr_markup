"""Текст меток датасета: нормализация символов и проверка по словарю модели.

Общий источник правил для обоих генераторов датасета: этот пайплайн
(`normalize_labels` / `alphabet_file` в POST /run) и балансировщик
doc-generator (импортирует модуль из ocr_markup так же, как pdf_extract), —
чтобы одна и та же картинка не получала разные метки.

Нормализация меняет только метку, не картинку: модель учится читать
типографские варианты как один символ словаря.
"""

import re
import unicodedata
from typing import FrozenSet, List

# Грузинский Мтаврули (U+1C90–U+1CB0, «капс») -> Мхедрули (U+10D0–U+10F0):
# не трогает регистр английских букв (в отличие от .lower()).
_MTAVRULI_TO_MKHEDRULI = {0x1C90 + i: 0x10D0 + i for i in range(33)}

# Среднее тире -> длинное (в русском Word «пробел-дефис-пробел» автозаменяется
# на среднее); все двойные типографские кавычки -> «"»; одинарные и апостроф ’ ->
# «'» (иначе «don’t» стало бы «don"t»). Ёлочки «» в словаре — остаются.
# Для сербского: исландская Ð (U+00D0) -> Đ (U+0110) и разложение односимвольных
# лигатур диграфов (Ǆ/ǅ/ǆ, Ǉ/ǈ/ǉ, Ǌ/ǋ/ǌ) в пары обычных букв.
LABEL_NORMALIZATION = str.maketrans(
    {
        "–": "—",
        "\u2212": "-",  # математический минус -> дефис
        "\u2011": "-",  # неразрывный дефис -> дефис
        "“": '"',
        "”": '"',
        "„": '"',
        "‟": '"',
        "‘": "'",
        "’": "'",
        "‚": "'",
        "‛": "'",
        "\u00a0": " ",
        "\u00d0": "\u0110",  # Ð -> Đ
        "\u01c4": "DŽ",
        "\u01c5": "Dž",
        "\u01c6": "dž",
        "\u01c7": "LJ",
        "\u01c8": "Lj",
        "\u01c9": "lj",
        "\u01ca": "NJ",
        "\u01cb": "Nj",
        "\u01cc": "nj",
        **_MTAVRULI_TO_MKHEDRULI,
    }
)


# Визуальные двойники кириллицы (RU + SR) и латиницы (EN + SR) в печатном тексте
# (на базе ocr_library_contrib/post_processing/utils/correctors.py::correct_cyr_lat +
# сербские Ј/J, ј/j; убраны пары м/m, г/r, и/u, У/Y, не совпадающие в печатном шрифте).
CYR_TO_LAT_HOMOGLYPHS = {
    "А": "A",
    "В": "B",
    "Е": "E",
    "Ј": "J",
    "К": "K",
    "М": "M",
    "Н": "H",
    "О": "O",
    "Р": "P",
    "С": "C",
    "Т": "T",
    "Х": "X",
    "а": "a",
    "е": "e",
    "ј": "j",
    "к": "k",
    "о": "o",
    "р": "p",
    "с": "c",
    "у": "y",
    "х": "x",
}
LAT_TO_CYR_HOMOGLYPHS = {v: k for k, v in CYR_TO_LAT_HOMOGLYPHS.items()}
_TO_CYR = str.maketrans(LAT_TO_CYR_HOMOGLYPHS)
_TO_LAT = str.maketrans(CYR_TO_LAT_HOMOGLYPHS)

_CYR_CHARS = frozenset(
    "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯабвгдеёжзийклмнопрстуфхцчшщъыьэюяЂЈЉЊЋЏђјљњћџ"
)
_LAT_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyzČčĆćĐđŠšŽž"
)
_UNAMBIG_CYR = _CYR_CHARS - frozenset(CYR_TO_LAT_HOMOGLYPHS)
_UNAMBIG_LAT = _LAT_CHARS - frozenset(LAT_TO_CYR_HOMOGLYPHS)
_CYR_LAT_WORD_RE = re.compile(r"[A-Za-zČčĆćĐđŠšŽžА-Яа-яЁёЂЈЉЊЋЏђјљњћџ]+")


def fix_mixed_script_homoglyphs(text: str) -> str:
    """Чинит гомоглифы только внутри смешанных слов (где в одном слове есть и кириллица,
    и латиница — например, «предвиђенo», «којe», «aдминистрaтивнo»).

    Односкриптовые слова (включая «23 °C», «В ≤ 0,1 mT», чистые английские и сербские
    слова) не трогает. Если слово целиком состоит из двойников обоих скриптов («којe»,
    «каo»), выбирает доминирующий скрипт всей строки.
    """
    if not text:
        return text

    line_u_cyr: int | None = None
    line_u_lat: int | None = None

    def _fix_word(match: re.Match[str]) -> str:
        nonlocal line_u_cyr, line_u_lat
        word = match.group(0)
        has_cyr = any(ch in _CYR_CHARS for ch in word)
        has_lat = any(ch in _LAT_CHARS for ch in word)
        if not (has_cyr and has_lat):
            return word
        u_cyr = any(ch in _UNAMBIG_CYR for ch in word)
        u_lat = any(ch in _UNAMBIG_LAT for ch in word)
        if u_cyr and not u_lat:
            return word.translate(_TO_CYR)
        if u_lat and not u_cyr:
            return word.translate(_TO_LAT)
        if not u_cyr and not u_lat:
            if line_u_cyr is None:
                line_u_cyr = sum(1 for ch in text if ch in _UNAMBIG_CYR)
                line_u_lat = sum(1 for ch in text if ch in _UNAMBIG_LAT)
            if line_u_cyr > (line_u_lat or 0):
                return word.translate(_TO_CYR)
            if (line_u_lat or 0) > line_u_cyr:
                return word.translate(_TO_LAT)
        return word

    return _CYR_LAT_WORD_RE.sub(_fix_word, text)


def normalize_label(text: str) -> str:
    """Метка с NFC-композицией, типографскими заменами и чисткой гомоглифов в смешанных словах."""
    return fix_mixed_script_homoglyphs(
        unicodedata.normalize("NFC", text).translate(LABEL_NORMALIZATION)
    )


def load_alphabet(path: str) -> FrozenSet[str]:
    """Словарь модели: по символу на строку (как ppocr/utils/dict/*.txt).
    Пробел допустим всегда (в PaddleOCR его добавляет use_space_char)."""
    with open(path, encoding="utf-8") as f:
        chars = {line.rstrip("\r\n") for line in f}
    chars.discard("")
    longer = sorted(c for c in chars if len(c) != 1)
    if longer:
        raise ValueError(
            f"{path}: в словаре должно быть по одному символу на строку, есть {longer[:5]}"
        )
    if not chars:
        raise ValueError(f"{path}: словарь пуст")
    return frozenset(chars | {" "})


def out_of_alphabet(text: str, alphabet: FrozenSet[str]) -> List[str]:
    """Символы метки, которых нет в словаре (по одному разу, в порядке появления)."""
    seen: List[str] = []
    for char in text:
        if char not in alphabet and char not in seen:
            seen.append(char)
    return seen
