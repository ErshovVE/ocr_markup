from datetime import datetime
from typing import Dict

import streamlit as st

from src.annotations import AnnotationManager
from src.i18n import t


def _render_stats(manager: AnnotationManager) -> None:
    st.sidebar.header(t("stats_header"))
    total = len(manager.records)
    marked = sum(1 for r in manager.records.values() if r.is_marked)
    st.sidebar.metric(t("total_label"), total)
    st.sidebar.metric(
        t("marked_label"), f"{marked} ({marked * 100 // total if total else 0}%)"
    )
    st.sidebar.metric(t("remaining_label"), total - marked)


def _render_save_all(manager: AnnotationManager) -> None:
    if st.sidebar.button(
        t("save_all_btn"),
        use_container_width=True,
        type="primary",
        key="sidebar_save_all",
    ):
        success, msg = manager.save_changes()
        if success:
            st.session_state.unsaved_changes = 0
            st.sidebar.success(t("saved_all_msg"))
        else:
            st.sidebar.error(msg)


def _format_backup_label(backup: Dict) -> str:
    try:
        timestamp_formatted = datetime.strptime(
            str(backup["timestamp"]), "%Y%m%d_%H%M%S"
        ).strftime("%d.%m %H:%M")
    except (KeyError, ValueError, TypeError):
        timestamp_formatted = str(backup.get("timestamp", "?"))
    operation_emoji = {"save": "💾", "delete": "🗑️", "manual": "✋"}.get(
        str(backup.get("operation", "")), "📝"
    )
    return f"{operation_emoji} {timestamp_formatted}"


def _reload_after_restore(manager: AnnotationManager) -> None:
    """Перезагружает AnnotationManager с диска после восстановления бэкапа,
    чтобы дальнейшее сохранение не затёрло восстановленный файл устаревшим состоянием."""
    reloaded = AnnotationManager(str(manager.base_dir), str(manager.annotation_file))
    try:
        content = manager.annotation_file.read_text(encoding="utf-8-sig")
    except OSError:
        st.session_state.manager = None
        return
    success, _ = reloaded.load_from_file(content)
    st.session_state.manager = reloaded if success else None
    st.session_state.unsaved_changes = 0
    st.session_state.current_idx = 0
    st.session_state.current_page = 0


def _render_backups(manager: AnnotationManager) -> None:
    st.sidebar.header(t("backups_header"))
    backups = manager.backup_manager.get_backups_list()
    if not backups:
        st.sidebar.caption(t("no_backups"))
        return

    st.sidebar.caption(
        t("backups_count", count=len(backups), max=manager.backup_manager.max_backups)
    )
    if st.sidebar.button(
        "📋",
        use_container_width=True,
        key="show_backups_btn",
        help=t("toggle_backups_help"),
    ):
        st.session_state.show_backups = not st.session_state.show_backups

    if not st.session_state.show_backups:
        return

    for i, backup in enumerate(backups):
        st.sidebar.caption(_format_backup_label(backup))
        backup_file = backup.get("file")
        if not backup_file:
            continue
        if st.sidebar.button(
            "↩️",
            key=f"restore_{i}",
            use_container_width=True,
            help=t("restore_help"),
        ):
            if manager.backup_manager.restore_backup(backup_file, manager.annotation_file):
                _reload_after_restore(manager)
                st.toast(t("restored_msg"))
                st.rerun()
            else:
                st.sidebar.error(t("generic_error"))


def render_sidebar(manager: AnnotationManager) -> None:
    """Отрисовывает сайдбар: статистика, сохранение, управление бэкапами."""
    _render_stats(manager)
    st.sidebar.divider()
    _render_save_all(manager)
    st.sidebar.divider()
    _render_backups(manager)
