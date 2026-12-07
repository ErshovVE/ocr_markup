"""Хранилище задач в памяти процесса.

Состояние задач (счётчики/статус) не переживает перезапуск backend'а — это
осознанное упрощение для одноразового спайка с одним одновременным заданием
на одной машине. Сами результаты (good.txt/needs_review.txt/debug.jsonl) не
теряются, так как пишутся на диск построчно (см. backend/dataset_io.py); чтобы
после рестарта можно было понять, чем закончилось прошлое задание, статус
дополнительно дублируется на диск снэпшотом (см. _write_snapshot) —
GET /jobs/status_snapshot читает его по output_dir, а не по job_id.
"""

import json
import os
import threading
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, FrozenSet, List, Literal, Optional, Sequence

from backend import pipeline, pipeline_vlm
from backend.config import (
    DEFAULT_ENGINES,
    DEFAULT_IOU_THRESHOLD,
    DEFAULT_MIN_AGREE,
    DEFAULT_VLM_MIN_AGREE,
)
from backend.degrade import DegradeOptions
from backend.detector import DEFAULT_DETECTOR_ENGINE
from backend.recognizers import DEFAULT_LATIN_MODEL_SIZE

JobStatus = Literal["running", "done", "error", "cancelled"]
SNAPSHOT_FILENAME = "_job_status.json"
MAX_STORED_ERRORS = 50
MAX_FINISHED_JOBS = 100


@dataclass
class JobState:
    status: JobStatus
    result: Optional[dict] = None
    error: Optional[str] = None
    docs_found: int = 0
    docs_processed: int = 0
    good_count: int = 0
    review_count: int = 0
    diverged_count: int = 0
    error_count: int = 0
    errors: Deque[str] = field(default_factory=lambda: deque(maxlen=MAX_STORED_ERRORS))
    cancel_event: threading.Event = field(default_factory=threading.Event)


@dataclass
class JobParams:
    input_dir: str
    output_dir: str
    threshold: float
    preferred_model: Optional[str] = None
    lang: str = "ru"
    latin_model_size: str = DEFAULT_LATIN_MODEL_SIZE
    extract_pdf_text_layer: bool = True
    detector_engine: str = DEFAULT_DETECTOR_ENGINE
    engines: Sequence[str] = DEFAULT_ENGINES
    min_agree: int = DEFAULT_MIN_AGREE
    mode: str = "consensus"
    vlm_engines: Optional[List[str]] = None
    vlm_min_agree: int = DEFAULT_VLM_MIN_AGREE
    iou_threshold: float = DEFAULT_IOU_THRESHOLD
    pdf_ocr_fallback: bool = True
    append_crop_size: bool = False
    normalize_labels: bool = False
    alphabet: Optional[FrozenSet[str]] = None
    degrade: Optional[DegradeOptions] = None


_jobs: Dict[str, JobState] = {}
_active_job_id: Optional[str] = None
_lock = threading.Lock()


def _snapshot_path(output_dir: str) -> str:
    return os.path.join(output_dir, SNAPSHOT_FILENAME)


def _write_snapshot(output_dir: str, state: JobState) -> None:
    """Атомарное дублирование статуса на диск через .tmp + os.replace."""
    path = _snapshot_path(output_dir)
    tmp_path = f"{path}.{threading.get_ident()}.tmp"
    try:
        data = status_dict(state)
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp_path, path)
    except OSError:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass


def status_dict(state: JobState) -> dict:
    """Потокобезопасный снимок JobState для GET /status/{job_id} и снэпшота."""
    with _lock:
        return {
            "status": state.status,
            "error": state.error,
            "docs_found": state.docs_found,
            "docs_processed": state.docs_processed,
            "good_count": state.good_count,
            "review_count": state.review_count,
            "diverged_count": state.diverged_count,
            "error_count": state.error_count,
            "errors": list(state.errors),
        }


def _run_job(job_id: str, params: JobParams) -> None:
    global _active_job_id
    with _lock:
        state = _jobs[job_id]

    def on_found(count: int) -> None:
        with _lock:
            state.docs_found = count

    def on_file_done() -> None:
        with _lock:
            state.docs_processed += 1
        _write_snapshot(params.output_dir, state)

    def on_line_done(bucket: str, diverged: bool) -> None:
        with _lock:
            if bucket == "good":
                state.good_count += 1
            else:
                state.review_count += 1
            if diverged:
                state.diverged_count += 1

    def on_error(msg: str) -> None:
        with _lock:
            state.error_count += 1
            state.errors.append(msg)

    def should_cancel() -> bool:
        return state.cancel_event.is_set()

    final_status: JobStatus = "error"
    try:
        if params.mode == "vlm":
            good_count, needs_review_count = pipeline_vlm.run(
                params.input_dir,
                params.output_dir,
                vlm_engines=params.vlm_engines,
                vlm_min_agree=params.vlm_min_agree,
                iou_threshold=params.iou_threshold,
                on_found=on_found,
                on_file_done=on_file_done,
                on_line_done=on_line_done,
                on_error=on_error,
                should_cancel=should_cancel,
                append_crop_size=params.append_crop_size,
                normalize_labels=params.normalize_labels,
                alphabet=params.alphabet,
            )
        else:
            good_count, needs_review_count = pipeline.run(
                params.input_dir,
                params.output_dir,
                params.threshold,
                params.preferred_model,
                params.lang,
                params.latin_model_size,
                params.extract_pdf_text_layer,
                params.detector_engine,
                engines=params.engines,
                min_agree=params.min_agree,
                on_found=on_found,
                on_file_done=on_file_done,
                on_line_done=on_line_done,
                on_error=on_error,
                should_cancel=should_cancel,
                pdf_ocr_fallback=params.pdf_ocr_fallback,
                append_crop_size=params.append_crop_size,
                normalize_labels=params.normalize_labels,
                alphabet=params.alphabet,
                degrade=params.degrade,
            )
        final_status = "cancelled" if state.cancel_event.is_set() else "done"
        with _lock:
            state.result = {
                "output_dir": params.output_dir,
                "good_count": good_count,
                "needs_review_count": needs_review_count,
            }
    except Exception as e:
        final_status = "error"
        with _lock:
            state.error = str(e)
    finally:
        with _lock:
            if _active_job_id == job_id:
                _active_job_id = None
            state.status = final_status
        _write_snapshot(params.output_dir, state)


def start_job(
    input_dir: str,
    output_dir: str,
    threshold: float,
    preferred_model: Optional[str] = None,
    lang: str = "ru",
    latin_model_size: str = DEFAULT_LATIN_MODEL_SIZE,
    extract_pdf_text_layer: bool = True,
    detector_engine: str = DEFAULT_DETECTOR_ENGINE,
    engines: Sequence[str] = DEFAULT_ENGINES,
    min_agree: int = DEFAULT_MIN_AGREE,
    mode: str = "consensus",
    vlm_engines: Optional[List[str]] = None,
    vlm_min_agree: int = DEFAULT_VLM_MIN_AGREE,
    iou_threshold: float = DEFAULT_IOU_THRESHOLD,
    pdf_ocr_fallback: bool = True,
    append_crop_size: bool = False,
    normalize_labels: bool = False,
    alphabet: Optional[FrozenSet[str]] = None,
    degrade: Optional[DegradeOptions] = None,
) -> str:
    """Запускает pipeline.run / pipeline_vlm.run в фоновом потоке и возвращает job_id."""
    global _active_job_id
    params = JobParams(
        input_dir=input_dir,
        output_dir=output_dir,
        threshold=threshold,
        preferred_model=preferred_model,
        lang=lang,
        latin_model_size=latin_model_size,
        extract_pdf_text_layer=extract_pdf_text_layer,
        detector_engine=detector_engine,
        engines=engines,
        min_agree=min_agree,
        mode=mode,
        vlm_engines=vlm_engines,
        vlm_min_agree=vlm_min_agree,
        iou_threshold=iou_threshold,
        pdf_ocr_fallback=pdf_ocr_fallback,
        append_crop_size=append_crop_size,
        normalize_labels=normalize_labels,
        alphabet=alphabet,
        degrade=degrade,
    )
    job_id = str(uuid.uuid4())
    with _lock:
        if _active_job_id is not None:
            raise RuntimeError(f"Уже выполняется задание {_active_job_id}")
        _prune_finished_jobs()
        _jobs[job_id] = JobState(status="running")
        _active_job_id = job_id
    thread = threading.Thread(target=_run_job, args=(job_id, params), daemon=True)
    thread.start()
    return job_id


def _prune_finished_jobs() -> None:
    """Оставляет в _jobs не более MAX_FINISHED_JOBS последних завершённых заданий. Под _lock."""
    finished = [job_id for job_id, state in _jobs.items() if state.status != "running"]
    for job_id in finished[: max(0, len(finished) - MAX_FINISHED_JOBS)]:
        del _jobs[job_id]


def get_job(job_id: str) -> Optional[JobState]:
    with _lock:
        return _jobs.get(job_id)


def get_active_job_id() -> Optional[str]:
    with _lock:
        return _active_job_id


def cancel_job(job_id: str) -> None:
    """Просит выполняющееся задание остановиться на ближайшей проверке."""
    with _lock:
        state = _jobs.get(job_id)
        if state is None:
            raise KeyError(f"Задание {job_id} не найдено")
        if state.status != "running":
            raise RuntimeError(f"Задание {job_id} уже не выполняется (status={state.status})")
        state.cancel_event.set()


def get_status_snapshot(output_dir: str) -> Optional[dict]:
    """Читает последний записанный на диск снэпшот статуса для output_dir."""
    try:
        with open(_snapshot_path(output_dir), "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
