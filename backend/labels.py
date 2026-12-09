"""Текст меток датасета: нормализация символов и проверка по словарю модели.

Общий источник правил для обоих генераторов датасета: этот пайплайн
(`normalize_labels` / `alphabet_file` в POST /run) и балансировщик
doc-generator (импортирует модуль из ocr_markup так же, как pdf_extract), —
чтобы одна и та же картинка не получала разные метки.

Нормализация меняет только метку, не картинку: модель учится читать
типографские варианты как один символ словаря.
"""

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


def normalize_label(text: str) -> str:
    """Метка с NFC-композицией и типографскими/каноническими заменами на символы словаря."""
    return unicodedata.normalize("NFC", text).translate(LABEL_NORMALIZATION)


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
