import logging
import os
from typing import Dict, List, Optional, Tuple

import requests
import streamlit as st

from src.annotations import AnnotationManager
from src.i18n import t

BACKEND_URL = os.environ.get("CONSENSUS_BACKEND_URL", "http://127.0.0.1:8756")
SLOW_TIMEOUT = 30
ENGINES = (("paddle", "PaddleOCR"), ("surya", "SuryaOCR"), ("tesseract", "Tesseract"))
ENGINE_LABELS = dict(ENGINES)
ENGINE_KEYS = tuple(k for k, _ in ENGINES)
DETECTOR_STATUS_KEYS = {
    "paddle": "paddle_detector",
    "surya": "surya_detector",
    "tesseract": "tesseract",
}
CONSENSUS_SCHEME_KEYS = ("1_of_1", "1_of_2", "2_of_2", "2_of_3")
CONSENSUS_SCHEME_ENGINES_COUNT = {"1_of_1": 1, "1_of_2": 2, "2_of_2": 2, "2_of_3": 3}
CONSENSUS_SCHEME_MIN_AGREE = {"1_of_1": 1, "1_of_2": 1, "2_of_2": 2, "2_of_3": 2}
DEFAULT_CONSENSUS_SCHEME = "2_of_3"

RUN_TYPE_KEYS = ("classic", "vlm")
VLM_MODELS = (
    ("paddleocr_vl", "PaddleOCR-VL 1.6"),
    ("glm_ocr", "GLM-OCR"),
    ("hunyuan_ocr", "HunyuanOCR"),
    ("dots_ocr", "dots.ocr"),
    ("unlimited_ocr", "Unlimited-OCR"),
)
VLM_MODEL_LABELS = dict(VLM_MODELS)
VLM_MODEL_KEYS = tuple(k for k, _ in VLM_MODELS)
DEFAULT_VLM_MODELS = ["paddleocr_vl"]
REVIEW_FILENAME = "review.txt"
_TERMINAL_STATUSES = ("done", "error", "cancelled")

logger = logging.getLogger(__name__)
_SESSION = requests.Session()


def _status_labels() -> Dict[str, str]:
    return {
        "ready": t("status_ready"),
        "checking": t("status_checking"),
        "error": t("status_error"),
        "not_checked": t("status_not_checked"),
    }


def _job_status_labels() -> Dict[str, str]:
    return {
        "running": t("job_status_running"),
        "done": t("job_status_done"),
        "error": t("job_status_error"),
        "cancelled": t("job_status_cancelled"),
    }


def _consensus_schemes() -> Dict[str, dict]:
    """Схемы сверки движков — локализованный label/help по CONSENSUS_SCHEME_KEYS."""
    return {
        key: {
            "label": t(f"scheme_{key}_label"),
            "engines_count": CONSENSUS_SCHEME_ENGINES_COUNT[key],
            "min_agree": CONSENSUS_SCHEME_MIN_AGREE[key],
            "help": t(f"scheme_{key}_help"),
        }
        for key in CONSENSUS_SCHEME_KEYS
    }


def render_generation_mode() -> None:
    """Отрисовывает режим авторазметки: статус моделей + запуск консенсуса + handoff."""
    st.header(t("gen_header"))
    tab_models, tab_run = st.tabs([t("gen_tab_models"), t("gen_tab_run")])
    with tab_models:
        _render_model_status()
    with tab_run:
        _render_run_controls()


def _render_engine_status_cell(
    col, status_key: str, downloadable: bool, key_prefix: str
) -> None:
    """Рисует статус одного движка в ячейке таблицы + кнопку «Скачать», если нужна."""
    info = st.session_state.models_status_cache.get(status_key, {})
    status = info.get("status", "not_checked")
    text = _status_labels().get(status, status)
    if info.get("detail"):
        text += f" · {info['detail']}"
    with col:
        st.write(text)
        if downloadable and status not in ("ready", "checking"):
            if st.button(t("download_btn"), key=f"prepare_{key_prefix}_{status_key}"):
                try:
                    resp = _SESSION.post(
                        f"{BACKEND_URL}/models/prepare",
                        json={"model": status_key},
                        timeout=5,
                    )
                    resp.raise_for_status()
                    st.session_state.pop("models_status_cache", None)
                    st.rerun()
                except Exception as e:
                    st.error(t("prepare_start_error", err=_format_backend_error(e)))


def _render_model_status() -> None:
    """Компактная таблица движок × (распознавание, детекция) + секция VLM."""
    if "models_status_cache" not in st.session_state:
        try:
            resp = _SESSION.get(f"{BACKEND_URL}/models/status", timeout=SLOW_TIMEOUT)
            resp.raise_for_status()
            st.session_state.models_status_cache = resp.json()
        except Exception as e:
            st.error(t("backend_unavailable", err=_format_backend_error(e)))
            return

    header = st.columns([2, 3, 3])
    header[0].markdown(t("engine_col"))
    header[1].markdown(t("recognition_col"))
    header[2].markdown(t("detection_col"))

    for name, label in ENGINES:
        row = st.columns([2, 3, 3])
        row[0].write(label)
        _render_engine_status_cell(row[1], name, name != "tesseract", "rec")
        det_key = DETECTOR_STATUS_KEYS[name]
        _render_engine_status_cell(row[2], det_key, det_key != "tesseract", "det")

    st.markdown(t("vlm_section_header"))
    for engine_id, label in VLM_MODELS:
        row = st.columns([2, 6])
        row[0].write(label)
        _render_engine_status_cell(row[1], f"vlm_{engine_id}", False, "vlm")

    if st.button(t("refresh_status_btn"), key="models_refresh"):
        st.session_state.pop("models_status_cache", None)
        st.rerun()


def _adopt_active_job() -> None:
    """Восстанавливает job_id уже выполняющегося задания в session_state."""
    try:
        resp = _SESSION.get(f"{BACKEND_URL}/jobs/active", timeout=5)
        resp.raise_for_status()
        job_id = resp.json().get("job_id")
        if job_id:
            st.session_state.consensus_job_id = job_id
    except Exception as e:
        logger.debug("Не удалось проверить активное задание: %s", e)


def _format_backend_error(e: Exception) -> str:
    """Достаёт JSON-поле detail из ответа FastAPI, если оно есть — иначе str(e)."""
    response = getattr(e, "response", None)
    if response is not None:
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = None
        if isinstance(detail, str) and detail:
            return detail
        if isinstance(detail, list) and detail:
            return "; ".join(
                str(item.get("msg", item)) if isinstance(item, dict) else str(item)
                for item in detail
            )
    return str(e)


def _render_go_to_manual_button(output_dir: str, diverged_count: int, key: str) -> None:
    """Кнопка перехода в ручную разметку результатов с полным сбросом состояния редактора."""
    disabled = not output_dir
    if st.button(
        t("go_to_manual_btn"), key=key, use_container_width=True, disabled=disabled
    ):
        manager = _build_manager_from_output(output_dir)
        if manager:
            st.session_state.manager = manager
            st.session_state.current_idx = 0
            st.session_state.current_page = 0
            st.session_state.unsaved_changes = len(manager.modified_records)
            st.session_state.confirm_delete = None
            st.session_state.show_backups = False
            if diverged_count > 0 and manager.get_image_list("diverged"):
                st.session_state.filter_option = "diverged"
            else:
                st.session_state.filter_option = "all"
            st.session_state.app_mode = "manual"
            st.rerun()


def _submit_run(payload: dict) -> None:
    """POST /run + разбор ответа — общий для классической и VLM-формы."""
    try:
        resp = _SESSION.post(f"{BACKEND_URL}/run", json=payload, timeout=SLOW_TIMEOUT)
        resp.raise_for_status()
        run_data = resp.json()
        st.session_state.consensus_job_id = run_data["job_id"]
        st.session_state.pop("consensus_status_data", None)
        st.session_state.pop("consensus_snapshot", None)
        st.success(t("run_started"))
        for warning in run_data.get("warnings", []):
            st.warning(warning)
    except Exception as e:
        st.error(t("run_start_error", err=_format_backend_error(e)))


def _render_label_options(prefix: str) -> Tuple[bool, Optional[str]]:
    """Нормализация меток и словарь модели — общие для обоих режимов."""
    normalize_labels = st.checkbox(
        t("normalize_labels_label"), value=False, key=f"{prefix}_normalize_labels"
    )
    alphabet_file = st.text_input(
        t("alphabet_file_label"),
        key=f"{prefix}_alphabet_file",
        placeholder=t("alphabet_file_placeholder"),
    ).strip()
    return normalize_labels, alphabet_file or None


def _render_vlm_run_form(input_dir: str, output_dir: str) -> None:
    """Форма запуска VLM-режима: выбор моделей + min_agree + порог IoU."""
    status_cache = st.session_state.get("models_status_cache", {})

    selected = st.multiselect(
        t("vlm_models_label"),
        list(VLM_MODEL_KEYS),
        default=DEFAULT_VLM_MODELS,
        format_func=VLM_MODEL_LABELS.get,
        help=t("vlm_models_help"),
        key="vlm_models",
    )
    for key in selected:
        if status_cache.get(f"vlm_{key}", {}).get("status") == "error":
            st.caption(t("vlm_endpoint_missing", name=VLM_MODEL_LABELS[key]))

    max_agree = max(1, len(selected))
    vlm_min_agree = (
        st.slider(t("vlm_min_agree_label"), 1, max_agree, 1, key="vlm_min_agree")
        if max_agree > 1
        else 1
    )
    iou_threshold = st.slider(
        t("iou_threshold_label"), 0.1, 0.9, 0.5, 0.05, key="vlm_iou_threshold"
    )

    append_crop_size = st.checkbox(t("append_crop_size_label"), value=False, key="vlm_crop_size")
    normalize_labels, alphabet_file = _render_label_options("vlm")

    if st.button(t("run_btn"), key="vlm_run"):
        if not selected:
            st.error(t("choose_vlm_models_error"))
        else:
            _submit_run(
                {
                    "mode": "vlm",
                    "input_dir": input_dir,
                    "output_dir": output_dir,
                    "vlm_engines": selected,
                    "vlm_min_agree": vlm_min_agree,
                    "iou_threshold": iou_threshold,
                    "append_crop_size": append_crop_size,
                    "normalize_labels": normalize_labels,
                    "alphabet_file": alphabet_file,
                }
            )


def _render_scheme_and_engines() -> Tuple[List[str], int, int, Optional[str]]:
    """Выбор схемы сверки, набора движков и предпочитаемой модели."""
    schemes = _consensus_schemes()
    scheme_key = st.selectbox(
        t("consensus_scheme_label"),
        list(schemes.keys()),
        index=list(schemes.keys()).index(DEFAULT_CONSENSUS_SCHEME),
        format_func=lambda k: schemes[k]["label"],
        key="consensus_scheme",
    )
    scheme = schemes[scheme_key]
    st.caption(scheme["help"])
    engines_count = scheme["engines_count"]
    min_agree = scheme["min_agree"]

    if engines_count == len(ENGINE_KEYS):
        engines = list(ENGINE_KEYS)
        st.caption(t("engines_prefix") + ", ".join(ENGINE_LABELS[e] for e in engines))
    elif engines_count == 1:
        engines = [
            st.selectbox(
                t("engine_select_label"),
                ENGINE_KEYS,
                format_func=lambda k: ENGINE_LABELS[k],
                key="consensus_single_engine",
            )
        ]
    else:
        engines = st.multiselect(
            t("engines_multiselect_label", count=engines_count),
            ENGINE_KEYS,
            format_func=lambda k: ENGINE_LABELS[k],
            max_selections=engines_count,
            key="consensus_multi_engines",
        )

    preferred = None
    if len(engines) >= 2:
        preferred = st.selectbox(
            t("preferred_model_label"),
            [None, *engines],
            format_func=lambda k: "—" if k is None else ENGINE_LABELS[k],
            key="consensus_preferred",
        )
    return engines, engines_count, min_agree, preferred


def _render_classic_run_form(input_dir: str, output_dir: str) -> None:
    col_det, col_thr = st.columns(2)
    detector_engine = col_det.selectbox(
        t("detector_engine_label"),
        list(ENGINE_KEYS),
        key="consensus_detector",
    )
    threshold = col_thr.slider(
        t("confidence_threshold_label"), 0.0, 1.0, 0.95, key="consensus_threshold"
    )

    engines, engines_count, min_agree, preferred = _render_scheme_and_engines()

    extract_pdf_text_layer = st.checkbox(
        t("extract_pdf_label"), value=True, key="consensus_extract_pdf"
    )
    append_crop_size = st.checkbox(
        t("append_crop_size_label"), value=False, key="consensus_crop_size"
    )
    normalize_labels, alphabet_file = _render_label_options("consensus")

    if st.button(t("run_btn"), key="consensus_run"):
        if len(engines) != engines_count:
            st.error(t("choose_exact_engines_error", count=engines_count))
        else:
            _submit_run(
                {
                    "mode": "consensus",
                    "input_dir": input_dir,
                    "output_dir": output_dir,
                    "score_threshold": threshold,
                    "preferred_model": preferred,
                    "extract_pdf_text_layer": extract_pdf_text_layer,
                    "detector_engine": detector_engine,
                    "engines": engines,
                    "min_agree": min_agree,
                    "append_crop_size": append_crop_size,
                    "normalize_labels": normalize_labels,
                    "alphabet_file": alphabet_file,
                }
            )


def _render_run_controls() -> None:
    if "consensus_job_id" not in st.session_state:
        _adopt_active_job()

    col_in, col_out = st.columns(2)
    input_dir = col_in.text_input(
        t("input_dir_label"), key="consensus_input", placeholder=t("working_dir_placeholder")
    ).strip()
    output_dir = col_out.text_input(
        t("output_dir_label"), key="consensus_output", placeholder=t("output_dir_placeholder")
    ).strip()

    run_type = st.radio(
        t("run_type_label"),
        list(RUN_TYPE_KEYS),
        format_func=lambda k: t("run_type_classic") if k == "classic" else t("run_type_vlm"),
        horizontal=True,
        help=t("run_type_help"),
        key="consensus_run_type",
    )
    if run_type == "vlm":
        _render_vlm_run_form(input_dir, output_dir)
    else:
        _render_classic_run_form(input_dir, output_dir)

    _render_job_tracker_section(output_dir)


def _render_active_job_actions(output_dir: str) -> None:
    col_to_manual, col_cancel = st.columns(2)
    status_data = st.session_state.get("consensus_status_data") or {}
    with col_to_manual:
        _render_go_to_manual_button(
            output_dir, status_data.get("diverged_count", 0), key="consensus_to_manual"
        )
    with col_cancel:
        if status_data.get("status") == "running" and st.button(
            t("cancel_btn_gen"), key="consensus_cancel"
        ):
            try:
                resp = _SESSION.post(
                    f"{BACKEND_URL}/jobs/{st.session_state.consensus_job_id}/cancel",
                    timeout=5,
                )
                resp.raise_for_status()
                st.info(t("cancelling_msg"))
            except Exception as e:
                st.error(t("cancel_error", err=_format_backend_error(e)))


def _render_snapshot_section(output_dir: str) -> None:
    if st.button(t("check_last_run_btn"), key="consensus_check_snapshot"):
        try:
            resp = _SESSION.get(
                f"{BACKEND_URL}/jobs/status_snapshot",
                params={"output_dir": output_dir},
                timeout=5,
            )
            if resp.status_code == 404:
                st.session_state.pop("consensus_snapshot", None)
                st.info(t("no_runs_yet"))
            else:
                resp.raise_for_status()
                st.session_state.consensus_snapshot = resp.json()
        except Exception as e:
            st.error(t("check_status_error", err=_format_backend_error(e)))

    snapshot = st.session_state.get("consensus_snapshot")
    if snapshot:
        _render_progress_tracker(snapshot)
        if snapshot.get("status") == "done":
            _render_go_to_manual_button(
                output_dir,
                snapshot.get("diverged_count", 0),
                key="consensus_to_manual_snapshot",
            )


def _render_job_tracker_section(output_dir: str) -> None:
    """Живой трекер job'а + восстановление статуса из снэпшота."""
    if st.session_state.get("consensus_job_id"):
        _render_live_tracker()
        _render_active_job_actions(output_dir)
    elif output_dir:
        _render_snapshot_section(output_dir)


@st.fragment(run_every="2s")
def _render_live_tracker() -> None:
    """Опрашивает GET /status раз в 2с, пока задание не завершится."""
    job_id = st.session_state.get("consensus_job_id")
    if not job_id:
        return

    prev_data = st.session_state.get("consensus_status_data")
    if prev_data and prev_data["status"] in _TERMINAL_STATUSES:
        _render_progress_tracker(prev_data)
        return

    try:
        resp = _SESSION.get(f"{BACKEND_URL}/status/{job_id}", timeout=5)
        resp.raise_for_status()
        new_data = resp.json()
        st.session_state.consensus_status_data = new_data
    except Exception as e:
        st.error(f"{t('status_error')}: {_format_backend_error(e)}")
        return

    _render_progress_tracker(new_data)
    if new_data.get("status") in _TERMINAL_STATUSES:
        # Полный rerun убирает кнопку «Отменить» снаружи фрагмента.
        st.rerun()


def _render_progress_tracker(status_data: Optional[dict]) -> None:
    """Отрисовывает трекер прогресса задания по данным GET /status."""
    if not status_data:
        return

    found = status_data.get("docs_found", 0)
    processed = status_data.get("docs_processed", 0)
    good = status_data.get("good_count", 0)
    review = status_data.get("review_count", 0)
    diverged = status_data.get("diverged_count", 0)
    error_count = status_data.get("error_count", 0)

    status_label = _job_status_labels().get(status_data["status"], status_data["status"])
    st.caption(t("docs_progress_caption", status=status_label, processed=processed, found=found))
    if status_data.get("error"):
        st.error(status_data["error"])

    col1, col2, col3, col4, col5 = st.columns(5)
    col1.metric(t("lines_total_metric"), good + review)
    col2.metric(t("good_metric"), good)
    col3.metric(t("review_metric"), review)
    col4.metric(t("diverged_metric"), diverged)
    col5.metric(t("errors_metric"), error_count)

    errors = status_data.get("errors") or []
    if errors:
        with st.expander(t("errors_timeouts_expander", count=len(errors))):
            for msg in errors:
                st.caption(msg)


def _line_image_name(line: str) -> str:
    """Имя картинки строки rec.txt-формата — ключ records у AnnotationManager."""
    return os.path.basename(line.split("\t", 1)[0].strip())


def _build_manager_from_output(output_dir: str) -> Optional[AnnotationManager]:
    """Строит AnnotationManager из результатов авторазметки в output_dir."""
    review_path = os.path.join(output_dir, REVIEW_FILENAME)
    manager = AnnotationManager(output_dir, review_path)
    sources = [(REVIEW_FILENAME, False)] if os.path.exists(review_path) else []
    sources += [("good.txt", True), ("needs_review.txt", False)]
    try:
        for fname, mark_as_done in sources:
            path = os.path.join(output_dir, fname)
            if not os.path.exists(path):
                continue
            with open(path, "r", encoding="utf-8") as f:
                lines = [line for line in f.read().splitlines() if line.strip()]
            if fname != REVIEW_FILENAME:
                lines = [line for line in lines if _line_image_name(line) not in manager.records]
            if not lines:
                continue
            contents = "\n".join(lines) + "\n"
            imported_names = {_line_image_name(line) for line in lines}
            success, error = manager.load_from_file(contents)
            if not success:
                st.error(t("import_error", fname=fname, err=error))
                continue
            if mark_as_done:
                for name in imported_names & manager.records.keys():
                    manager.records[name].is_marked = True
                    manager.modified_records.add(name)
    except Exception as e:
        st.error(t("import_general_error", err=e))
        return None

    if not manager.records:
        st.warning(t("no_results_found"))
        return None

    return manager
