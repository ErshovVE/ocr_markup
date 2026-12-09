import pytest

from backend.labels import load_alphabet, normalize_label, out_of_alphabet
from backend.pipeline import _finalize_line


def test_normalize_label_maps_typographic_variants():
    assert normalize_label("„Нормы” – “x” ‘y’ don’t 5−3 a\u2011b") == '"Нормы" — "x" \'y\' don\'t 5-3 a-b'


def test_normalize_label_keeps_dictionary_symbols():
    text = "«ёлочки» — длинное - дефис \"прямые\" 'апостроф'"
    assert normalize_label(text) == text


def test_normalize_label_georgian_mtavruli_preserves_en_case():
    # Мтаврули U+1C90..U+1CB0 -> Мхедрули U+10D0..U+10F0, английский регистр сохраняется
    assert normalize_label("ᲡᲐᲥᲐᲠᲗᲕᲔᲚᲝ NATO") == "საქართველო NATO"


def test_normalize_label_serbian_nfc_eth_digraphs_and_nbsp():
    # NFD c+U+030C -> č, исландская Ð -> Đ, лигатуры диграфов Ǆ/ǅ/ǆ Ǉ/ǈ/ǉ Ǌ/ǋ/ǌ, NBSP -> пробел
    raw = "c\u030c\u00a0\u00d0 \u01c4 \u01c5 \u01c6 \u01c7 \u01c8 \u01c9 \u01ca \u01cb \u01cc"
    assert normalize_label(raw) == "č Đ DŽ Dž dž LJ Lj lj NJ Nj nj"


def test_load_alphabet_one_symbol_per_line(tmp_path):
    path = tmp_path / "dict.txt"
    path.write_text("а\nб\r\n—\n\n", encoding="utf-8")
    assert load_alphabet(str(path)) == frozenset({"а", "б", "—", " "})


@pytest.mark.parametrize("content", ["", "\n\n", "аб\nв\n"])
def test_load_alphabet_rejects_bad_files(tmp_path, content):
    path = tmp_path / "dict.txt"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError):
        load_alphabet(str(path))


def test_out_of_alphabet_lists_each_symbol_once():
    alphabet = frozenset("абв ")
    assert out_of_alphabet("а£б£ ©", alphabet) == ["£", "©"]
    assert out_of_alphabet("аб в", alphabet) == []


@pytest.mark.parametrize(
    "bucket, text, normalize, alphabet, expected",
    [
        ("good", "„а”", False, None, ("good", "„а”")),
        ("good", "„а”", True, None, ("good", '"а"')),
        # нормализация до проверки: „ ” становятся " — в словаре
        ("good", "„а”", True, frozenset('а"'), ("good", '"а"')),
        ("good", "а£", True, frozenset("а"), ("needs_review", "а£")),
        # needs_review остаётся needs_review
        ("needs_review", "а", False, frozenset("а"), ("needs_review", "а")),
    ],
)
def test_finalize_line(bucket, text, normalize, alphabet, expected):
    assert _finalize_line(bucket, text, normalize, alphabet) == expected
