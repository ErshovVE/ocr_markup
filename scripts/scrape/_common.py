"""Общие утилиты для скрейперов датасета (scripts/scrape/commons.py, stroyinf.py)."""

import email.utils
import html
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

import requests

MAX_RETRIES = 5
RETRYABLE_STATUSES = (429, 500, 502, 503, 504)

WINDOWS_BAD_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_TAG_RE = re.compile(r"<[^>]+>")
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def strip_html(value: str) -> str:
    """Убирает HTML-теги, декодирует сущности и схлопывает пробелы."""
    text = html.unescape(_TAG_RE.sub(" ", value or ""))
    return " ".join(text.split())


def sanitize_stem(value: str, fallback: str = "file") -> str:
    """Очищает имя файла от запрещённых в Windows символов и зарезервированных имён."""
    stem = WINDOWS_BAD_RE.sub("_", value or "")
    stem = re.sub(r"\s+", "_", stem).strip("._") or fallback
    if stem.upper() in _WINDOWS_RESERVED:
        stem = f"_{stem}"
    return stem


def parse_retry_after(header: Optional[str], fallback: float) -> float:
    """Разбирает Retry-After (секунды или HTTP-date по RFC 9110), иначе fallback."""
    if not header:
        return fallback
    raw = header.strip()
    try:
        return max(0.0, float(int(raw)))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError, OverflowError):
        return fallback


def get_with_retries(
    session: requests.Session,
    url: str,
    *,
    timeout: int = 60,
    retries: int = MAX_RETRIES,
    **kwargs,
) -> requests.Response:
    """GET с повторами при сетевых сбоях и HTTP 429/5xx."""
    for attempt in range(retries):
        try:
            resp = session.get(url, timeout=timeout, **kwargs)
        except requests.RequestException as exc:
            wait = 2**attempt
            print(f"  сетевая ошибка ({exc}); повтор через {wait} с", file=sys.stderr)
            if attempt + 1 < retries:
                time.sleep(wait)
            continue
        if resp.status_code in RETRYABLE_STATUSES:
            wait = parse_retry_after(resp.headers.get("Retry-After"), float(2**attempt))
            close = getattr(resp, "close", None)
            if close:
                close()
            print(f"  HTTP {resp.status_code}; повтор через {wait:.0f} с", file=sys.stderr)
            if attempt + 1 < retries:
                time.sleep(wait)
            continue
        resp.raise_for_status()
        return resp
    raise RuntimeError(f"не удалось получить {url} за {retries} попыток")


def load_jsonl_records(path: Path) -> Iterator[dict]:
    """Читает JSONL, пропуская пустые и оборванные строки с предупреждением."""
    if not path.exists():
        return
    with open(path, encoding="utf-8") as fh:
        for line_no, line in enumerate(fh, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError as exc:
                print(f"  пропуск битой строки {line_no} в {path}: {exc}", file=sys.stderr)
                continue
            if isinstance(rec, dict):
                yield rec


def build_session(user_agent: str) -> requests.Session:
    session = requests.Session()
    session.headers["User-Agent"] = user_agent
    return session
