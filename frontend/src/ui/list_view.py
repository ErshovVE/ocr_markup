from typing import Dict, List

import streamlit as st

from src.annotations import AnnotationManager
from src.i18n import t


def filter_options() -> Dict[str, str]:
    """Локализованные варианты фильтра списка изображений."""
    return {
        "all": t("filter_all"),
        "unmarked": t("filter_unmarked"),
        "marked": t("filter_marked"),
        "diverged": t("filter_diverged"),
    }


def render_filter_radio(key: str = "filter_radio") -> None:
    """Отрисовывает переключатель фильтра и синхронизирует session_state."""
    options = filter_options()
    keys = list(options.keys())
    labels = list(options.values())
    current_key = st.session_state.get("filter_option", "all")
    if current_key not in options:
        current_key = "all"

    selected = st.radio(
        t("show_label"),
        labels,
        index=keys.index(current_key),
        key=key,
        horizontal=True,
    )
    new_filter = keys[labels.index(selected)]
    if new_filter != st.session_state.filter_option:
        st.session_state.filter_option = new_filter
        st.session_state.current_page = 0
        st.session_state.current_idx = 0
        st.rerun()


def _escape_markdown(text: str) -> str:
    return text.replace("\\", "\\\\").replace("_", "\\_").replace("*", "\\*")


def _render_page_items(
    manager: AnnotationManager, filtered_images: List[str], start: int, end: int
) -> None:
    with st.container(height=350):
        for offset, img_name in enumerate(filtered_images[start:end]):
            record = manager.records[img_name]
            status = "✅" if record.is_marked else "❓"
            diverged_marker = "⚠️ " if record.diverged else ""
            display = f"{status} {diverged_marker}{img_name}"
            filtered_idx = start + offset

            if filtered_idx == st.session_state.current_idx:
                st.markdown(f"**→ {_escape_markdown(display)}**")
            elif st.button(display, key=f"img_{filtered_idx}", use_container_width=True):
                st.session_state.current_idx = filtered_idx
                st.rerun()


def _render_pagination(total_pages: int) -> None:
    col1, col2, col3 = st.columns([1, 2, 1])
    with col1:
        if st.button(
            "◀",
            disabled=st.session_state.current_page == 0,
            key="prev_page_btn",
            use_container_width=True,
        ):
            st.session_state.current_page -= 1
            st.rerun()
    with col2:
        st.markdown(
            f"<div style='text-align:center'>{st.session_state.current_page + 1}"
            f" / {total_pages}</div>",
            unsafe_allow_html=True,
        )
    with col3:
        if st.button(
            "▶",
            disabled=st.session_state.current_page == total_pages - 1,
            key="next_page_btn",
            use_container_width=True,
        ):
            st.session_state.current_page += 1
            st.rerun()


def render_image_list(manager: AnnotationManager, filtered_images: List[str]) -> None:
    """Отрисовывает список изображений с пагинацией."""
    st.subheader(t("image_list_header"))
    render_filter_radio(key="filter_radio")

    total = len(filtered_images)
    page_size = st.session_state.page_size
    total_pages = max(1, (total + page_size - 1) // page_size)

    if st.session_state.current_page >= total_pages:
        st.session_state.current_page = total_pages - 1

    start = st.session_state.current_page * page_size
    end = min(start + page_size, total)

    _render_page_items(manager, filtered_images, start, end)
    _render_pagination(total_pages)
