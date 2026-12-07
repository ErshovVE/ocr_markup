# Runbook

<p align="center">
  <strong>Language:</strong>
  <a href="../RUNBOOK.md">English</a> |
  <b>🇷🇺 Русский</b>
</p>

Локальный спайк без продакшн-деплоя, CI/CD или системы алертинга — этот
runbook покрывает только то, что реально существует: запуск, проверку
состояния и типичные проблемы. Не содержит процедур эскалации/on-call, так
как их в проекте нет.

## Запуск

### Локально (без Docker)
```bash
# Frontend
cd frontend && streamlit run app.py --server.enableXsrfProtection=false

# Backend (из корня репозитория — абсолютные импорты backend.*)
uvicorn backend.main:app --host 127.0.0.1 --port 8756 --reload
```
Важно: рабочие директории в UI вводятся как `/data/...` — это конвенция
Docker-монтирования (см. ниже), при нативном запуске такого пути не
существует. Указывайте реальный путь на хосте либо запускайте через Docker
Compose, чтобы `/data/...` резолвился как обычно.

### Docker Compose
```bash
docker compose up -d --build --force-recreate
```
Frontend: http://localhost:8501, backend: http://localhost:8756. Подробности
монтирования `./data` и volume'ов моделей — в `docs/docker.md`.

С серверами VLM-моделей (режим VLM-авторазметки — по умолчанию не поднимаются):
```bash
docker compose --profile vlm-cpu up -d --build --force-recreate   # CPU: llama.cpp
docker compose --profile vlm-gpu up -d --build --force-recreate   # или GPU: CUDA-сборка llama.cpp
```
Один движок (llama.cpp) обслуживает все пять моделей, в памяти — не больше одной.
Тот же флаг `--profile` нужно повторять в `docker compose down`/`logs`/`ps`,
иначе сервисы из профилей игнорируются. Первый запуск скачивает несколько ГБ
весов (`vlm-models` — одноразовый init-контейнер, завершается по окончании).
Подробности — `docs/docker.md` (раздел «VLM-режим»).

**`--build --force-recreate` обязательны при любом изменении кода**, просто
`docker compose up -d` недостаточно: `docker-compose.yml` монтирует volume'ом
только `./data:/data`, исходники (`frontend/src`, `app.py`, весь `backend/`)
копируются в образ при сборке. Без пересборки+пересоздания контейнер
продолжает крутить старый код — команда завершится успешно, но изменения
не применятся, без единой ошибки.

Передеплой одного сервиса (быстрее, чем пересборка обоих):
```bash
docker compose build frontend && docker compose up -d --force-recreate --no-deps frontend
docker compose build backend  && docker compose up -d --force-recreate --no-deps backend
```

Проверка, что передеплой реально применился — не полагаться на вывод
команды, а проверить содержимое контейнера напрямую:
```bash
docker exec ocr_markup-frontend-1 grep -c "<изменённый_символ>" /app/src/<file>.py
docker exec ocr_markup-backend-1  grep -c "<изменённый_символ>" /app/backend/<file>.py
```

## Проверка состояния ("health check")

Backend не имеет отдельного `/health`, но `GET /models/status` даёт
эквивалентный сигнал готовности:

```bash
curl http://127.0.0.1:8756/models/status
```
Ответ: `{"paddle": {...}, "surya": {...}, "paddle_detector": {...}, "surya_detector": {...}, "tesseract": {...}}`, каждое —
`{"status": "not_checked"|"checking"|"ready"|"error", "detail": ...}`.
Кроме того, в ответе есть по ключу `vlm_<id>` на каждый VLM-движок
(`vlm_paddleocr_vl`, `vlm_glm_ocr`, `vlm_hunyuan_ocr`, `vlm_dots_ocr`,
`vlm_unlimited_ocr`) — пинг `/v1/models` этого движка, кэшируется на несколько секунд.
Frontend запрашивает и кэширует этот эндпоинт в `generation_view.py::_render_model_status` (обновляется по кнопке).

Job-статус конкретного запуска: `GET /status/{job_id}` →
`{"status": "running"|"done"|"error"|"cancelled", "error": ..., "error_count": ...,
"errors": [...]}` — `errors` хранит последние 50 сообщений об ошибках/таймаутах
строк/файлов (сам `error_count` не ограничен).

Активное задание без известного `job_id`: `GET /jobs/active` →
`{"job_id": str|null}`. Статус последнего запуска на конкретную `output_dir`,
переживающий рестарт backend'а (в отличие от предыдущих двух — job_id и
`_jobs` теряются вместе с памятью процесса): `GET /jobs/status_snapshot?output_dir=...`
(404, если для этой папки ещё не было запусков).

## Типичные проблемы

| Симптом | Причина | Что делать |
|---|---|---|
| После передеплоя код как будто не изменился | Контейнер пересоздан из старого образа — `up -d` без `--build`/`--force-recreate` не подхватывает изменения исходников (см. «Запуск» выше) | Пересобрать образ и пересоздать контейнер (`--build --force-recreate`), проверить содержимое контейнера через `docker exec ... grep` |
| Путь `/data/...` внезапно "не находится", рабочая папка как будто пропала | Приложение запущено нативным процессом в обход Docker Compose — `./data` на хосте цел, но `/data` вне контейнера не существует | Проверить `ls ./data` на хосте (данные на месте), поднять контейнеры через `docker compose up -d` |
| Порт 8501/8756 уже занят, либо `netstat -ano` показывает два процесса на одном порту | На практике встречался осиротевший `wslrelay.exe` (проброс порта WSL2 от Docker Desktop) рядом с нативным процессом на том же порту | Сначала `tasklist /FI "PID eq <pid>"`, чтобы понять, что именно за процесс, прежде чем его останавливать; затем поднять чисто через Docker Compose |
| `models/status.tesseract == "error"` | Системный Tesseract не установлен или отсутствует языковой пакет | Установить `tesseract-ocr`, проверить `tesseract --list-langs` содержит `rus`/`eng` (см. `backend/README.md`) |
| Первый запуск backend'а очень долгий | PaddleOCR/SuryaOCR скачивают модели при первом использовании | Дождаться; при повторных запусках через Docker — убедиться, что volume'ы `paddleocr-models`/`surya-models` не пересозданы. `POST /run` теперь возвращает `warnings`, если нужная модель ещё не готова — эта же информация видна в UI сразу после запуска |
| Job "застрял" в `running` после перезапуска backend'а | Статус задания хранится в памяти процесса (`backend/jobs.py::_jobs`), теряется при рестарте | Сами `good.txt`/`needs_review.txt`/`debug.jsonl`/`crops/` не теряются (пишутся на диск построчно) — узнать, чем закончилось задание, можно через `GET /jobs/status_snapshot?output_dir=...` (снэпшот статуса, переживающий рестарт) |
| Задание нужно остановить вручную | — | `POST /jobs/{job_id}/cancel` (или кнопка «⏹ Отменить» в UI). Отмена кооперативная — проверяется между файлами/страницами/строками, не мгновенная; уже записанное не теряется |
| Один движок (Paddle/Surya/Tesseract) стабильно таймаутится на конкретных строках, `error_count` растёт | Ожидаемо для по-настоящему зависшего вызова — `_run_engines_with_timeout` (`backend/pipeline.py`) отдаёт этой строке пустой результат и продолжает; каждый вызов — одноразовый поток, зависание не отнимает мощность у будущих строк/job'ов | Смотреть `errors` в `/status`/`/jobs/status_snapshot` для конкретных сообщений. Если весь job выглядит замершим (не растёт `docs_processed` минутами) — это уже не про таймаут движка, смотреть `docker logs ocr_markup-backend-1` |
| `vlm_<id> == "error"`, detail «эндпоинт недоступен» | llama-server не запущен (не включён compose-профиль), `vlm-models` ещё качает веса, или `VLM_ENDPOINT` указывает не туда | `docker compose --profile vlm-cpu ps` / `logs vlm-models llama-vlm`; под Docker адрес должен быть `http://llama-vlm:8080`, а не `localhost` — для запуска в Docker уберите `VLM_ENDPOINT` из `.env` |
| `vlm_<id> == "error"`, модель «не загрузилась» или «нет в пресетах» | GGUF не скачан (исключён через `VLM_MODELS` или загрузка прервалась) либо не хватает RAM | `docker compose logs llama-vlm`; перезапустить `docker compose --profile vlm-cpu up vlm-models`; на слабой машине держите `VLM_MODELS_MAX=1` |
| Горячие клавиши ←/→ не работают | JS-обработчик матчится по буквальному тексту кнопок, легко ломается косметическими изменениями | См. хрупкое место в `docs/architecture.md`; проверить, не изменился ли текст кнопок в `editor_view.py` |
| Повёрнутое изображение показывает старую превьюшку | Кэш `st.cache_data` не сброшен корректно | См. хрупкое место в `docs/architecture.md` (связка `image_ops.py`) |
| `POST /run` с `degrade_page_share > 0` отвечает 422 с упоминанием augraphy | В окружении backend не установлена `augraphy` (набор эффектов собирается при проверке запроса) | Переустановить `backend/requirements.txt` / пересобрать образ backend; проверить `python -c "import augraphy"` |
| В `/status` ошибки «Порча страницы не удалась …» или в логах `libpng error: bad adaptive filter value` | Внутренний сбой Augraphy/numba на одной странице; сообщение libpng — BleedThrough читает страницу из общего `augraphy_cache/`, пока другой процесс её перезаписывает | Ничего не теряется: страница режется с чистого рендера. Если так на каждой странице — убрать сбойный эффект через `degrade_effects` |
| В рабочей папке появилась `augraphy_cache/` | Augraphy держит там до 30 последних страниц для BleedThrough («оборот» листа) | Ожидаемо, размер ограничен, папка в `.gitignore`; между прогонами можно удалить |
| `POST /run` принимает произвольный путь и перезаписывает файлы там | Ограничение путей опционально: активно при заданном `OCR_DATA_ROOT` (в Docker Compose задаётся `OCR_DATA_ROOT=/data`), отключено по умолчанию при нативном запуске | Задайте `OCR_DATA_ROOT` или запускайте через Docker Compose; не открывайте backend без аутентификации на общей/многопользовательской машине (см. `backend/README.md`) |

## Откат

Нет CI/CD и нет тегированных релизов — откат = `git revert`/`git checkout`
нужного коммита в `main`. Для Docker-образов — пересборка и пересоздание
контейнеров после отката кода:
```bash
docker compose build && docker compose up -d --force-recreate
```
Именованные volume'ы с моделями откатывать не нужно (формат кэша моделей не
версионируется в этом репозитории). Данные под `./data` — размеченные
файлы, `good.txt`/`needs_review.txt`/`debug.jsonl`/`crops/` — откатом кода
не затрагиваются, они не versioned вместе с кодом. Откатывать код
незавершённого job'а бессмысленно — сначала отменить задание
(`POST /jobs/{job_id}/cancel`), затем откатывать и передеплоить.

## Мониторинг и алертинг

Не настроены. Единственный сигнал — ручной опрос `/models/status`,
`/status/{job_id}` / `/jobs/status_snapshot` (см. выше) либо логи процесса
(`docker logs ocr_markup-frontend-1` / `ocr_markup-backend-1`, либо
`uvicorn`/`streamlit` stdout при нативном запуске).
