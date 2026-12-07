import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

import streamlit as st

from src.i18n import t


class BackupManager:
    """Управление резервными копиями с ротацией"""

    def __init__(self, base_dir: Path, max_backups: int = 5) -> None:
        self.base_dir = base_dir
        self.backup_dir = base_dir / ".backups"
        self.max_backups = max_backups
        self.backup_dir.mkdir(exist_ok=True)

        self.metadata_file = self.backup_dir / "metadata.json"
        self.metadata = self._load_metadata()

    def _safe_backup_path(self, backup_name: str) -> Optional[Path]:
        """Проверяет, что имя бэкапа — простое имя файла строго внутри backup_dir."""
        if not isinstance(backup_name, str) or not backup_name:
            return None
        if Path(backup_name).name != backup_name:
            return None
        resolved_dir = self.backup_dir.resolve()
        candidate = (self.backup_dir / backup_name).resolve()
        if not candidate.is_relative_to(resolved_dir):
            return None
        return candidate

    def _load_metadata(self) -> Dict:
        """Загружает метаданные бэкапов с проверкой схемы."""
        if self.metadata_file.exists():
            try:
                data = json.loads(self.metadata_file.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("backups"), list):
                    return data
            except (OSError, json.JSONDecodeError):
                pass
        return {"backups": []}

    def _save_metadata(self) -> None:
        """Сохраняет метаданные атомарно (tmp + replace)."""
        tmp = self.metadata_file.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(self.metadata, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        os.replace(tmp, self.metadata_file)

    def _unique_backup_name(self, source_file: Path, timestamp: str) -> str:
        """Гарантирует уникальное имя файла даже при нескольких вызовах в одну секунду."""
        base_name = f"{source_file.stem}_{timestamp}.backup{source_file.suffix}"
        if not (self.backup_dir / base_name).exists():
            return base_name
        suffix = 1
        while True:
            candidate = f"{source_file.stem}_{timestamp}_{suffix}.backup{source_file.suffix}"
            if not (self.backup_dir / candidate).exists():
                return candidate
            suffix += 1

    def create_backup(
        self, source_file: Path, operation: str = "manual"
    ) -> Optional[Path]:
        """Создает резервную копию."""
        if not source_file.exists():
            return None

        try:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_name = self._unique_backup_name(source_file, timestamp)
            backup_path = self.backup_dir / backup_name

            shutil.copy2(source_file, backup_path)

            self.metadata["backups"].append(
                {
                    "file": backup_name,
                    "timestamp": timestamp,
                    "operation": operation,
                    "original": str(source_file.name),
                }
            )

            to_remove = self._prune_metadata()
            self._save_metadata()
            self._unlink_removed(to_remove)

            return backup_path
        except Exception as e:
            st.error(t("backup_create_error", err=e))
            return None

    def _prune_metadata(self) -> List[Dict]:
        """Отсекает старые записи в metadata["backups"], возвращая вытесненные."""
        backups = self.metadata["backups"]
        if len(backups) <= self.max_backups:
            return []
        to_remove = backups[: -self.max_backups]
        self.metadata["backups"] = backups[-self.max_backups :]
        return to_remove

    def _unlink_removed(self, to_remove: List[Dict]) -> None:
        kept_files = {b.get("file") for b in self.metadata["backups"] if isinstance(b, dict)}
        for backup_info in to_remove:
            if not isinstance(backup_info, dict):
                continue
            fname = backup_info.get("file")
            if not fname or fname in kept_files:
                continue
            backup_file = self._safe_backup_path(fname)
            if backup_file is not None and backup_file.exists():
                backup_file.unlink()

    def _rotate_backups(self) -> None:
        """Удаляет старые бэкапы, оставляя только последние max_backups."""
        to_remove = self._prune_metadata()
        self._unlink_removed(to_remove)

    def restore_backup(self, backup_name: str, target_file: Path) -> bool:
        """Атомарно восстанавливает файл из бэкапа."""
        backup_path = self._safe_backup_path(backup_name)
        if backup_path is None or not backup_path.exists():
            return False

        tmp_target = target_file.with_name(f"{target_file.name}.restore.tmp")
        try:
            shutil.copy2(backup_path, tmp_target)
            os.replace(tmp_target, target_file)
            return True
        except Exception as e:
            if tmp_target.exists():
                try:
                    tmp_target.unlink()
                except OSError:
                    pass
            st.error(t("backup_restore_error", err=e))
            return False

    def get_backups_list(self) -> List[Dict]:
        """Возвращает список доступных бэкапов."""
        items = [b for b in self.metadata.get("backups", []) if isinstance(b, dict)]
        return sorted(items, key=lambda x: str(x.get("timestamp", "")), reverse=True)
