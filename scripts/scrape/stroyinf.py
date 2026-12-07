"""Скачивает нормативы (РТМ/ОСТ/РД/ГОСТ) с files.stroyinf.ru для OCR-датасета.

    python scripts/scrape/stroyinf.py --out data/stroyinf --limit 50
    python scripts/scrape/stroyinf.py --out data/stroyinf_modern --min-year 1992 --max-year 2100

По умолчанию — советские (год <= 1991); --min-year/--max-year задают другой диапазон.

Результат в --out:
  pdf/<id>.pdf     — исходные сканы; папку можно отдавать backend'у как input_dir;
  documents.jsonl  — по строке на документ: обозначение, название, год, url,
                     sha256 файла и диагностика текстового слоя.

Повторный запуск продолжает: документы из documents.jsonl пропускаются, уже
лежащий на диске PDF не качается заново, файл с тем же sha256 под другим
id не сохраняется (дубль). --limit — размер набора в целом, а не за запуск.

Нужны requests и зависимости backend/pdf_extract.py (pypdfium2, numpy);
эвристики слоя — общие с backend (backend/text_layer_quality.py).
"""

import argparse
import hashlib
import html
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlparse

import pypdfium2 as pdfium
import requests

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))
# backend/ импортируется абсолютно (backend.*) — нужен корень репозитория в пути
_REPO_ROOT = str(_SCRIPT_DIR.parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from _common import (  # noqa: E402
    MAX_RETRIES,
    build_session,
    get_with_retries,
    load_jsonl_records,
    sanitize_stem,
    strip_html,
)
from backend import pdf_extract, text_layer_quality  # noqa: E402

BASE_URL = "https://files.stroyinf.ru"
DEFAULT_GROUPS = ["РТМ", "ОСТ", "РД", "ГОСТ"]
DEFAULT_USER_AGENT = "ocr-markup-stroyinf-scraper/1.0 (https://github.com/ErshovVE/ocr_markup)"
MAX_LIST_PAGES = 1000

_ROW = re.compile(r"<tr class='m3'>(.*?)</tr>", re.S)
_CELL = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
_PDF = re.compile(r"href='(https?://[^']+/Data2?/[^']+\.pdf)'[^>]*title='([^']*)'")
_DATE = re.compile(r"\b\d{2}\.\d{2}\.(\d{4})\b")


def decode_html(raw: bytes) -> str:
    """Страницы stroyinf в utf-8, но на всякий случай — откат на cp1251."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1251", errors="replace")


def parse_groups(page: str) -> Dict[str, str]:
    """Главная /list2.htm -> {название группы: id каталога}."""
    return {
        html.unescape(name).strip(): gid
        for gid, name in re.findall(r"href='/list2/(\d+)-0\.htm'[^>]*>([^<]+)</a>", page)
    }


def parse_catalog(page: str, allowed_host: Optional[str] = None) -> List[dict]:
    """Страница каталога -> [{id, designation, title, date, status, pdf_url}]."""
    docs: List[dict] = []
    for row in _ROW.findall(page):
        link = _PDF.search(row)
        cells = _CELL.findall(row)
        if not link or len(cells) < 4:
            continue
        url, designation = link.groups()
        if allowed_host and urlparse(url).netloc.lower() != allowed_host.lower():
            continue
        raw_id = Path(urlparse(url).path).stem
        docs.append(
            {
                "id": sanitize_stem(raw_id, fallback="doc"),
                "designation": html.unescape(designation).strip(),
                "title": strip_html(cells[1]),
                "date": strip_html(cells[2]),
                "status": strip_html(cells[3]),
                "pdf_url": url,
            }
        )
    return docs


def doc_year(doc: dict) -> Optional[int]:
    """Год документа: из даты введения, иначе из хвоста обозначения ('РТМ 3-72-70')."""
    match = _DATE.search(doc.get("date", ""))
    if match:
        return int(match.group(1))
    tail = re.search(r"[-–](\d{2}|\d{4})\s*$", doc.get("designation", ""))
    if not tail:
        return None
    year = int(tail.group(1))
    if year >= 100:
        return year
    pivot = datetime.now().year % 100
    return 1900 + year if year > pivot else 2000 + year


def diagnose_pdf(path: Path) -> dict:
    pdf = pdfium.PdfDocument(str(path))
    try:
        return text_layer_quality.diagnose_layer(
            [pdf_extract.page_words(pdf[i]) for i in range(len(pdf))]
        )
    finally:
        pdf.close()


class StroyinfClient:
    def __init__(
        self, session: requests.Session, delay: float = 1.0, base_url: str = BASE_URL
    ) -> None:
        self.session = session
        self.delay = delay
        self.base_url = base_url
        self._allowed_host = urlparse(base_url).netloc

    def get(self, url: str, **kwargs) -> requests.Response:
        resp = get_with_retries(self.session, url, timeout=120, retries=MAX_RETRIES, **kwargs)
        time.sleep(self.delay)
        return resp

    def download_pdf(self, url: str, target_path: Path) -> str:
        """Потоково скачивает PDF (.part -> replace), проверяя %PDF и считая sha256."""
        if self._allowed_host and urlparse(url).netloc.lower() != self._allowed_host.lower():
            raise RuntimeError(f"неожиданный хост PDF: {url}")
        resp = self.get(url, stream=True)
        tmp = target_path.with_suffix(".pdf.part")
        hasher = hashlib.sha256()
        first_chunk = True
        try:
            with open(tmp, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=1 << 16):
                    if not chunk:
                        continue
                    if first_chunk:
                        if not chunk.startswith(b"%PDF"):
                            raise RuntimeError("ответ не похож на PDF")
                        first_chunk = False
                    hasher.update(chunk)
                    fh.write(chunk)
            if first_chunk:
                raise RuntimeError("пустой ответ вместо PDF")
            tmp.replace(target_path)
            return hasher.hexdigest()
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        finally:
            close = getattr(resp, "close", None)
            if close:
                close()

    def groups(self) -> Dict[str, str]:
        return parse_groups(decode_html(self.get(f"{self.base_url}/list2.htm").content))

    def catalog(self, gid: str, group: str) -> Iterator[dict]:
        for n in range(MAX_LIST_PAGES):
            page = decode_html(self.get(f"{self.base_url}/list2/{gid}-{n}.htm").content)
            docs = parse_catalog(page, allowed_host=self._allowed_host)
            if not docs:
                return
            for doc in docs:
                yield {**doc, "group": group}
            if f"/list2/{gid}-{n + 1}.htm" not in page:
                return


def round_robin(iterables: Sequence[Iterable]) -> Iterator:
    """По одному элементу из каждого источника по очереди — выборка разнообразнее."""
    iterators = [iter(it) for it in iterables]
    while iterators:
        alive = []
        for it in iterators:
            item = next(it, None)
            if item is not None:
                alive.append(it)
                yield item
        iterators = alive


def iter_candidates(client: StroyinfClient, args: argparse.Namespace) -> Iterator[dict]:
    groups = client.groups()
    catalogs = []
    for name in args.group:
        if name not in groups:
            print(f"группа «{name}» не найдена на сайте, пропуск", file=sys.stderr)
            continue
        catalogs.append(client.catalog(groups[name], name))
    for doc in round_robin(catalogs):
        doc["year"] = doc_year(doc)
        if doc["year"] is not None and args.min_year <= doc["year"] <= args.max_year:
            yield doc


def load_seen(path: Path) -> Tuple[Set[str], Set[str]]:
    ids: Set[str] = set()
    hashes: Set[str] = set()
    for rec in load_jsonl_records(path):
        if "id" in rec:
            ids.add(rec["id"])
        if rec.get("sha256"):
            hashes.add(rec["sha256"])
    return ids, hashes


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def fetch_pdf(client: StroyinfClient, doc: dict, pdf_dir: Path) -> Tuple[Path, str]:
    """-> (путь, sha256). Уже лежащий на диске файл не качается заново."""
    safe_id = sanitize_stem(doc["id"], fallback="doc")
    path = pdf_dir / f"{safe_id}.pdf"
    if path.exists():
        return path, _sha256_file(path)
    if hasattr(client, "download_pdf"):
        sha = client.download_pdf(doc["pdf_url"], path)
        return path, sha
    data = client.get(doc["pdf_url"]).content
    if not data.startswith(b"%PDF"):
        raise RuntimeError("ответ не похож на PDF")
    tmp = path.with_suffix(".pdf.part")
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return path, hashlib.sha256(data).hexdigest()


def run(client: StroyinfClient, args: argparse.Namespace) -> int:
    out = Path(args.out)
    pdf_dir = out / "pdf"
    pdf_dir.mkdir(parents=True, exist_ok=True)
    docs_path = out / "documents.jsonl"
    seen_ids, seen_hashes = load_seen(docs_path)
    if args.limit and len(seen_ids) >= args.limit:
        print(f"Готово: лимит {args.limit} уже достигнут ({len(seen_ids)} в {out})")
        return 0
    saved = 0
    with open(docs_path, "a", encoding="utf-8") as fh:
        for doc in iter_candidates(client, args):
            if args.limit and len(seen_ids) >= args.limit:
                break
            if doc["id"] in seen_ids:
                continue
            try:
                path, sha = fetch_pdf(client, doc, pdf_dir)
            except (requests.RequestException, OSError, RuntimeError) as exc:
                print(f"  пропуск {doc['designation']}: {exc}", file=sys.stderr)
                continue
            if sha in seen_hashes:
                print(f"  дубль {doc['designation']} (sha256 уже есть), пропуск")
                path.unlink(missing_ok=True)
                continue
            try:
                layer = diagnose_pdf(path)
            except (pdfium.PdfiumError, RuntimeError) as exc:
                layer = {"error": str(exc), "recommend": "ocr"}
            record = {**doc, "file": f"pdf/{path.name}", "sha256": sha, "layer": layer}
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()
            seen_ids.add(doc["id"])
            seen_hashes.add(sha)
            saved += 1
            print(
                f"[{len(seen_ids)}] {doc['designation']} ({doc['year']}): "
                f"слой {layer.get('median_quality')} -> {layer['recommend']}",
                flush=True,
            )
    print(f"Готово: новых документов {saved}, всего {len(seen_ids)} в {out}")
    return saved


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", required=True, help="папка результата")
    parser.add_argument(
        "--group", action="append", help=f"группа каталога (по умолчанию {DEFAULT_GROUPS})"
    )
    parser.add_argument(
        "--limit", type=int, default=50, help="размер набора в документах (0 — без лимита)"
    )
    parser.add_argument(
        "--min-year", type=int, default=0, help="только документы с года (включительно)"
    )
    parser.add_argument(
        "--max-year", type=int, default=1991, help="только документы до года (включительно)"
    )
    parser.add_argument("--delay", type=float, default=1.0, help="пауза между запросами, с")
    parser.add_argument("--user-agent", default=DEFAULT_USER_AGENT)
    args = parser.parse_args(argv)
    if args.limit < 0:
        parser.error("--limit должен быть >= 0")
    if args.delay < 0:
        parser.error("--delay должен быть >= 0")
    args.group = args.group or DEFAULT_GROUPS
    return args


def main(argv: Optional[Sequence[str]] = None) -> None:
    args = parse_args(argv)
    session = build_session(args.user_agent)
    run(StroyinfClient(session, delay=args.delay), args)


if __name__ == "__main__":
    main()
