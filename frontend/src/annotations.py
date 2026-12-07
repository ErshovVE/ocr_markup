import json
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import streamlit as st

from src.backup import BackupManager
from src.i18n import t
from src.models import ImageRecord

DEBUG_FILENAME = "debug.jsonl"
_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp")
_CROP_SIZE_SUFFIX_RE = re.compile(r"^(.*)\t(\d+)\t(\d+)$", re.DOTALL)

logger = logging.getLogger(__name__)


def split_crop_size(annotation: str) -> Tuple[str, Optional[Tuple[int, int]]]:
    """Отделяет от текста аннотации хвост "\\t{w}\\t{h}", если он есть.
    Возвращает (текст, (w, h)) или (текст, None)."""
    match = _CROP_SIZE_SUFFIX_RE.match(annotation)
    if not match:
        return annotation, None
    return match.group(1), (int(match.group(2)), int(match.group(3)))


def format_line(relative_path: str, annotation: str, crop_size: Optional[Tuple[int, int]]) -> str:
    """Строка rec.txt-формата (без перевода строки); размер кропа — только если был."""
    if crop_size is None:
        return f"{relative_path}\t{annotation}"
    width, height = crop_size
    return f"{relative_path}\t{annotation}\t{width}\t{height}"


def _atomic_write_text(path: Path, content: str) -> None:
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


class AnnotationManager:
    """Класс для управления аннотациями с отложенным сохранением"""

    def __init__(self, base_dir: str, annotation_file: str) -> None:
        self.base_dir = Path(base_dir)
        self.annotation_file = Path(annotation_file)
        self.records: Dict[str, ImageRecord] = {}
        self.modified_records: Set[str] = set()
        self.cache_path: Optional[Path] = None
        self.backup_manager = BackupManager(self.base_dir)
        self.debug_by_path: Dict[str, dict] = {}
        self._debug_file_loaded = False
        self._dirty = False

    def _record_key(self, absolute_path: Path, relative_path: str) -> str:
        """Базовое имя файла — ключ по умолчанию; при коллизии имён из разных
        подпапок переключается на нормализованный relative_path, чтобы не затереть запись."""
        name = absolute_path.name
        existing = self.records.get(name)
        if existing is None or existing.relative_path == relative_path:
            return name
        return relative_path.replace("\\", "/")

    def load_from_file(self, file_contents: str) -> Tuple[bool, str]:
        """Загружает данные из файла."""
        try:
            resolved_base_dir = self.base_dir.resolve()
            skipped_missing = 0
            for line in file_contents.splitlines():
                if not line.strip():
                    continue
                parts = line.split("\t", 1)
                relative_path = parts[0].strip()
                annotation, crop_size = (
                    split_crop_size(parts[1]) if len(parts) == 2 else ("", None)
                )
                annotation = annotation.strip()

                absolute_path = (self.base_dir / relative_path).resolve()
                if not absolute_path.is_relative_to(resolved_base_dir):
                    continue
                if not (
                    absolute_path.exists() and absolute_path.suffix.lower() in _IMAGE_EXTENSIONS
                ):
                    if relative_path and absolute_path.suffix.lower() in _IMAGE_EXTENSIONS:
                        skipped_missing += 1
                    continue

                key = self._record_key(absolute_path, relative_path)
                self.records[key] = ImageRecord(
                    relative_path=relative_path,
                    absolute_path=str(absolute_path),
                    annotation=annotation,
                    crop_size=crop_size,
                )

            if skipped_missing:
                st.warning(t("rows_skipped_missing_image", count=skipped_missing))

            if not self.records:
                return False, t("no_image_files_found")

            self._load_status_cache()
            self._load_debug_file()
            return True, ""

        except Exception as e:
            return False, t("load_error", err=e)

    def _load_debug_file(self) -> None:
        """Загружает debug.jsonl (детали авторазметки) с защитой от битых строк."""
        if not self._debug_file_loaded:
            self._debug_file_loaded = True
            debug_path = self.base_dir / DEBUG_FILENAME
            if debug_path.exists():
                self._parse_debug_file(debug_path)

        for image_record in self.records.values():
            debug_record = self.debug_by_path.get(image_record.relative_path)
            if debug_record:
                image_record.diverged = bool(debug_record.get("diverged", False))

    def _parse_debug_file(self, debug_path: Path) -> None:
        try:
            lines = debug_path.read_text(encoding="utf-8").splitlines()
        except OSError as e:
            logger.warning("Не удалось прочитать %s: %s", debug_path, e)
            return
        for idx, line in enumerate(lines, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except json.JSONDecodeError as e:
                logger.warning("Пропуск битой строки %d в %s: %s", idx, debug_path, e)
                continue
            crop_path = record.get("crop") if isinstance(record, dict) else None
            if crop_path:
                self.debug_by_path[crop_path] = record

    def _load_status_cache(self) -> None:
        """Загружает кэш статусов."""
        if not self.records:
            return

        first_rel_path = next(iter(self.records.values())).relative_path
        first_dir = Path(first_rel_path).parts[0] if first_rel_path else None
        if first_dir:
            self.cache_path = self.base_dir / first_dir / "status_cache.txt"
        else:
            self.cache_path = self.base_dir / "status_cache.txt"

        if not self.cache_path.exists():
            return
        try:
            marked_images = self.cache_path.read_text(encoding="utf-8").splitlines()
            for img_name in marked_images:
                img_name = img_name.strip()
                if img_name in self.records:
                    self.records[img_name].is_marked = True
        except OSError as e:
            logger.warning("Не удалось прочитать %s: %s", self.cache_path, e)

    def update_annotation(self, img_name: str, new_text: str) -> None:
        """Обновляет аннотацию для изображения."""
        if img_name in self.records:
            self.records[img_name].annotation = new_text
            self.records[img_name].is_marked = True
            self.modified_records.add(img_name)
            self._dirty = True

    def swap_crop_size(self, img_name: str) -> bool:
        """После поворота кропа на 90° меняет местами ширину и высоту в
        записанном размере (если строка его несёт). Возвращает True, если размер был изменён."""
        record = self.records.get(img_name)
        if record is None or record.crop_size is None:
            return False
        width, height = record.crop_size
        record.crop_size = (height, width)
        self.modified_records.add(img_name)
        self._dirty = True
        return True

    def delete_record(self, img_name: str, create_backup: bool = True) -> bool:
        """Удаляет запись об изображении."""
        if img_name not in self.records:
            return False

        record = self.records[img_name]

        if create_backup:
            self.backup_manager.create_backup(self.annotation_file, operation="delete")

        try:
            os.remove(record.absolute_path)
        except OSError as e:
            st.error(t("file_delete_error", err=e))
            return False

        del self.records[img_name]
        self.modified_records.discard(img_name)
        self._dirty = True
        return True

    def save_changes(self, create_backup: bool = True) -> Tuple[bool, str]:
        """Атомарно сохраняет все изменения (включая удаление последней записи)."""
        if not self._dirty and not self.modified_records and not self.records:
            return True, ""

        try:
            if create_backup and self.annotation_file.exists():
                backup_path = self.backup_manager.create_backup(
                    self.annotation_file, operation="save"
                )
                if backup_path:
                    st.info(t("backup_created", name=backup_path.name))

            lines = [
                format_line(record.relative_path, record.annotation, record.crop_size) + "\n"
                for record in self.records.values()
            ]
            _atomic_write_text(self.annotation_file, "".join(lines))

            if self.cache_path:
                self.cache_path.parent.mkdir(parents=True, exist_ok=True)
                marked_names = [name for name, rec in self.records.items() if rec.is_marked]
                content = ("\n".join(sorted(marked_names)) + "\n") if marked_names else ""
                _atomic_write_text(self.cache_path, content)

            self.modified_records.clear()
            self._dirty = False
            return True, t("changes_saved")

        except Exception as e:
            return False, t("save_error", err=e)

    def get_image_list(self, filter_type: str = "all") -> List[str]:
        """Возвращает отфильтрованный список имен изображений."""
        if filter_type == "unmarked":
            return [name for name, rec in self.records.items() if not rec.is_marked]
        if filter_type == "marked":
            return [name for name, rec in self.records.items() if rec.is_marked]
        if filter_type == "diverged":
            return [name for name, rec in self.records.items() if rec.diverged]
        return list(self.records.keys())


def save_as_handwritten(manager: AnnotationManager, img_name: str, annotation: str) -> bool:
    """Сохраняет изображение как рукописный текст."""
    try:
        record = manager.records[img_name]

        handwritten_root = (manager.base_dir / "handwritten_images").resolve()
        dest_path = (handwritten_root / record.relative_path).resolve()
        if not dest_path.is_relative_to(handwritten_root):
            st.error(t("handwritten_save_error", err=t("invalid_dest_path")))
            return False
        dest_path.parent.mkdir(parents=True, exist_ok=True)

        shutil.copy2(record.absolute_path, dest_path)

        handwritten_txt = manager.base_dir / "handwritten.txt"
        rel_path = f"handwritten_images/{record.relative_path}".replace("\\", "/")
        new_line = format_line(rel_path, annotation, record.crop_size)

        needs_leading_newline = False
        if handwritten_txt.exists():
            raw_content = handwritten_txt.read_text(encoding="utf-8")
            if new_line in raw_content.splitlines():
                st.info(t("handwritten_exists"))
                return True
            needs_leading_newline = bool(raw_content) and not raw_content.endswith("\n")

        with open(handwritten_txt, "a", encoding="utf-8") as f:
            if needs_leading_newline:
                f.write("\n")
            f.write(new_line + "\n")

        return True
    except Exception as e:
        st.error(t("handwritten_save_error", err=e))
        return False
