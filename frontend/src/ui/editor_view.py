from typing import List

import streamlit as st

from src.annotations import AnnotationManager, save_as_handwritten
from src.hotkeys import register_hotkeys
from src.i18n import t
from src.image_ops import load_and_resize_image, rotate_image
from src.models import ImageRecord


def _sync_page_to_idx() -> None:
    """Держит current_page синхронным с current_idx при навигации из редактора."""
    page_size = st.session_state.get("page_size", 50)
    if page_size > 0:
        st.session_state.current_page = st.session_state.current_idx // page_size


def _render_delete_confirm(manager: AnnotationManager, current_name: str) -> bool:
    """Отрисовывает модальное окно подтверждения удаления. Возвращает True, если окно показано."""
    if st.session_state.confirm_delete != current_name:
        return False

    st.error(t("confirm_delete_msg", name=current_name))

    col_confirm1, col_confirm2 = st.columns(2)
    with col_confirm1:
        if st.button(
            t("yes_btn"),
            type="primary",
            key=f"delete_confirm_{current_name}",
            use_container_width=True,
        ):
            if manager.delete_record(current_name, create_backup=True):
                success, msg = manager.save_changes(create_backup=False)
                if success:
                    st.session_state.unsaved_changes = 0
                    st.toast(t("deleted_success"))
                else:
                    st.error(msg)
                st.session_state.confirm_delete = None
                st.rerun()
    with col_confirm2:
        if st.button(
            t("cancel_btn"),
            key=f"delete_cancel_{current_name}",
            use_container_width=True,
        ):
            st.session_state.confirm_delete = None
            st.rerun()
    return True


def _render_edit_form(
    manager: AnnotationManager, current_name: str, record: ImageRecord, img_names: List[str]
) -> None:
    """Отрисовывает форму редактирования текста аннотации."""
    with st.form(key=f"form_{current_name}"):
        text_value = st.text_area(
            t("text_label"), value=record.annotation, key=f"input_{current_name}", height=80
        )

        col1, col2 = st.columns(2)
        with col1:
            submit = st.form_submit_button(
                t("confirm_btn"), use_container_width=True, type="primary"
            )
        with col2:
            handwritten = st.form_submit_button(t("handwritten_btn"), use_container_width=True)

        if submit:
            clean_text = text_value.replace("\n", " ").replace("\r", " ").strip()
            manager.update_annotation(current_name, clean_text)
            st.session_state.unsaved_changes += 1

            if st.session_state.unsaved_changes >= 10:
                success, msg = manager.save_changes()
                if success:
                    st.session_state.unsaved_changes = 0
                    st.toast(t("autosave_msg"))
                else:
                    st.error(msg)
            else:
                st.toast(t("in_memory_msg", count=st.session_state.unsaved_changes))

            if st.session_state.current_idx < len(img_names) - 1:
                st.session_state.current_idx += 1
                _sync_page_to_idx()
            st.rerun()

        if handwritten:
            clean_text = text_value.replace("\n", " ").replace("\r", " ").strip()
            if save_as_handwritten(manager, current_name, clean_text):
                st.success(t("saved_msg"))


def _handle_rotate(
    manager: AnnotationManager, record: ImageRecord, current_name: str, direction: str
) -> None:
    if rotate_image(record.absolute_path, direction):
        if manager.swap_crop_size(current_name):
            st.session_state.unsaved_changes += 1
        st.rerun()


def _render_action_buttons(
    manager: AnnotationManager, record: ImageRecord, current_name: str, img_names: List[str]
) -> None:
    """Отрисовывает кнопки действий: удаление, поворот, навигация.

    Кнопки «←» и «→» намеренно не проходят через i18n — см. src/hotkeys.py.
    """
    col1, col2, col3, col4, col5 = st.columns(5)

    with col1:
        if st.button(
            "🗑️",
            use_container_width=True,
            key=f"delete_btn_{current_name}",
            help=t("delete_help"),
        ):
            st.session_state.confirm_delete = current_name
            st.rerun()

    with col2:
        if st.button(
            "↶",
            use_container_width=True,
            key=f"rotate_left_{current_name}",
            help=t("rotate_left_help"),
        ):
            _handle_rotate(manager, record, current_name, "left")

    with col3:
        if st.button(
            "↷",
            use_container_width=True,
            key=f"rotate_right_{current_name}",
            help=t("rotate_right_help"),
        ):
            _handle_rotate(manager, record, current_name, "right")

    with col4:
        if st.button(
            "←",
            use_container_width=True,
            disabled=st.session_state.current_idx == 0,
            key=f"prev_{current_name}",
            help=t("prev_help"),
        ):
            st.session_state.current_idx -= 1
            _sync_page_to_idx()
            st.rerun()

    with col5:
        if st.button(
            "→",
            use_container_width=True,
            disabled=st.session_state.current_idx >= len(img_names) - 1,
            key=f"next_{current_name}",
            help=t("next_help"),
        ):
            st.session_state.current_idx += 1
            _sync_page_to_idx()
            st.rerun()


def _render_unsaved_banner(manager: AnnotationManager, current_name: str) -> None:
    """Отрисовывает индикатор несохраненных изменений с кнопкой сохранения."""
    if st.session_state.unsaved_changes <= 0:
        return

    col_warn, col_save = st.columns([2, 1])
    with col_warn:
        st.caption(t("unsaved_caption", count=st.session_state.unsaved_changes))
    with col_save:
        if st.button(
            t("save_btn"),
            type="primary",
            key=f"save_now_{current_name}",
            use_container_width=True,
        ):
            success, msg = manager.save_changes()
            if success:
                st.session_state.unsaved_changes = 0
                st.toast(t("changes_saved"))
                st.rerun()
            else:
                st.error(msg)


def _render_engine_details(manager: AnnotationManager, record: ImageRecord) -> None:
    """Показывает, что видел каждый движок авторазметки (из debug.jsonl)."""
    debug_record = manager.debug_by_path.get(record.relative_path)
    if not debug_record:
        return

    label = t("engines_seen_label")
    if record.diverged:
        label += t("diverged_suffix")

    with st.expander(label):
        winner = debug_record.get("engine")
        for engine_name, engine_result in debug_record.get("engines", {}).items():
            text = engine_result.get("text", "")
            score = engine_result.get("score", 0.0)
            marker = "🏆 " if engine_name == winner else ""
            st.caption(f"{marker}**{engine_name}** ({score:.2f}): {text or t('empty_placeholder')}")


def render_image_editor(manager: AnnotationManager, img_names: List[str]) -> None:
    """Отрисовывает редактор изображения."""
    if not img_names:
        st.warning(t("no_images_editor"))
        return

    if st.session_state.current_idx >= len(img_names):
        st.session_state.current_idx = len(img_names) - 1
    if st.session_state.current_idx < 0:
        st.session_state.current_idx = 0

    current_name = img_names[st.session_state.current_idx]
    record = manager.records[current_name]

    title = f"📷 {current_name}"
    if record.diverged:
        title += " ⚠️"
    st.subheader(title)

    image = load_and_resize_image(record.absolute_path, max_height=80, max_width=1200)
    if image:
        st.image(image)

    _render_engine_details(manager, record)

    if _render_delete_confirm(manager, current_name):
        return

    _render_edit_form(manager, current_name, record, img_names)
    _render_action_buttons(manager, record, current_name, img_names)
    _render_unsaved_banner(manager, current_name)

    st.caption(t("nav_hint"))
    register_hotkeys()
