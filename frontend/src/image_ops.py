import os
from typing import Optional

import streamlit as st
from PIL import Image

from src.i18n import t

# Потолок против decompression-bomb: крафтовая огромная картинка из
# произвольной папки иначе раздувает память при декоде. За 2× порога PIL
# сам кидает Image.DecompressionBombError (ловится вызывающими try/except).
Image.MAX_IMAGE_PIXELS = 64_000_000


@st.cache_data
def _load_and_resize_cached(
    image_path: str, max_height: int = 100, max_width: int = 1000
) -> Image.Image:
    """Внутренний кэшируемый загрузчик: при ошибке бросает исключение,
    чтобы st.cache_data не кэшировал None на временный сбой."""
    with Image.open(image_path) as raw:
        image = raw.convert("RGB")
    w, h = image.size
    scale = min(max_height / h, max_width / w)
    new_w = max(1, int(w * scale))
    new_h = max(1, int(h * scale))
    return image.resize((new_w, new_h), Image.Resampling.LANCZOS)


def load_and_resize_image(
    image_path: str, max_height: int = 100, max_width: int = 1000
) -> Optional[Image.Image]:
    """Загружает и изменяет размер изображения с кэшированием."""
    try:
        return _load_and_resize_cached(image_path, max_height=max_height, max_width=max_width)
    except Exception as e:
        st.error(t("image_load_error", err=e))
        return None


load_and_resize_image.clear = _load_and_resize_cached.clear  # type: ignore[attr-defined]


def _lossless_save_kwargs(ext: str) -> dict:
    """Параметры save() при повороте, чтобы не пережимать картинку."""
    ext = ext.lower()
    if ext == ".webp":
        return {"lossless": True, "quality": 100}
    if ext in (".jpg", ".jpeg"):
        return {"quality": 95, "subsampling": 0}
    return {}


# NOTE: load_and_resize_image.clear() only works because both functions live
# in this module — see docs/architecture.md
def rotate_image(image_path: str, direction: str) -> bool:
    """Поворачивает изображение на 90 градусов и атомарно подменяет оригинал."""
    base, ext = os.path.splitext(image_path)
    tmp_path = f"{base}.rot.tmp{ext}"
    try:
        with Image.open(image_path) as image:
            image.load()
            angle = -90 if direction == "right" else 90
            rotated = image.rotate(angle, expand=True)
        rotated.save(tmp_path, **_lossless_save_kwargs(ext))
        os.replace(tmp_path, image_path)
        load_and_resize_image.clear()
        return True
    except Exception as e:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        st.error(t("image_rotate_error", err=e))
        return False
