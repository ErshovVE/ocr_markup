import os
from typing import Optional

import streamlit as st

from src.annotations import AnnotationManager
from src.i18n import t
from src.ui.editor_view import render_image_editor
from src.ui.list_view import render_filter_radio, render_image_list
from src.ui.sidebar import render_sidebar


def _decode_uploaded_text(raw: bytes) -> Optional[str]:
    """Декодирует загруженный .txt (UTF-8 с/без BOM, затем CP1251)."""
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return None


def _init_manual_manager() -> Optional[AnnotationManager]:
    """Загрузка .txt и инициализация AnnotationManager для ручного режима."""
    uploaded_file = st.file_uploader(t("upload_label"), type=["txt"])
    if not uploaded_file:
        return None

    working_dir = st.text_input(
        t("working_dir_label"), placeholder=t("working_dir_placeholder")
    ).strip()
    if not working_dir:
        st.warning(t("working_dir_warning"))
        return None
    if not os.path.isdir(working_dir):
        st.error(t("dir_not_exist_error"))
        return None

    # os.path.basename: uploaded_file.name задаётся клиентом; без этого
    # имя вида "../../evil.txt" увело бы запись save_changes за working_dir.
    annotation_file = os.path.join(working_dir, os.path.basename(uploaded_file.name))
    manager = AnnotationManager(working_dir, annotation_file)

    file_contents = _decode_uploaded_text(uploaded_file.read())
    if file_contents is None:
        st.error(t("file_decode_error", err="UTF-8 / CP1251"))
        return None

    success, error = manager.load_from_file(file_contents)
    if not success:
        st.error(error)
        return None
    return manager


def render_manual_mode() -> None:
    """Отрисовывает режим ручной разметки: загрузка файла + список/редактор/сайдбар."""
    if st.session_state.manager is None:
        manager = _init_manual_manager()
        if manager is None:
            return
        st.session_state.manager = manager

    manager = st.session_state.manager
    filtered = manager.get_image_list(st.session_state.filter_option)

    if not filtered:
        st.warning(t("no_images_filter_warning"))
        render_filter_radio(key="empty_filter")
        render_sidebar(manager)
        return

    col1, col2 = st.columns([1, 2])
    with col1:
        render_image_list(manager, filtered)
    with col2:
        render_image_editor(manager, filtered)

    render_sidebar(manager)
