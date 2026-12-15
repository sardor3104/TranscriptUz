# Telegram-бот транскрипции Zoom-записей (узбекский язык)

Production-ready бот на **Python 3.12 + aiogram 3 + Google Gemini**. Принимает аудио- и
видеофайлы (в том числе записи Zoom), извлекает дорожку речи, транскрибирует её через
Gemini и присылает готовый `.txt`.

- До **5 одновременных транскрипций глобально**, лимит общий для всех контейнеров
  (атомарный Lua-скрипт в Redis, а не просто `asyncio.Semaphore`).
- Остальные задания ждут в очереди и видят свою позицию.
- Два режима вывода: **Default** (спикеры, без времени) и **WithTime**
  (`[HH:MM:SS] So‘zlovchi N:`), режим хранится в PostgreSQL и фиксируется в задаче.
- Длинные записи нормализуются в 16 kHz mono FLAC, режутся на настраиваемые куски с
  перекрытием, транскрибируются последовательно и склеиваются без потери и дублей
  текста на границах.
- Файлы не читаются в память целиком: временные файлы на диске + Files API Gemini
  для больших кусков; после задачи всё удаляется.

---

## Содержание

1. [Архитектура](#архитектура)
2. [Быстрый старт (Docker)](#быстрый-старт-docker)
3. [Локальный запуск (Windows / Linux)](#локальный-запуск-windows--linux)
4. [Переменные окружения](#переменные-окружения)
5. [Команды бота](#команды-бота)
6. [Режимы транскрипции](#режимы-транскрипции)
7. [Очередь и конкурентность](#очередь-и-конкурентность)
8. [Длинные записи](#длинные-записи)
9. [HTTP API и мониторинг](#http-api-и-мониторинг)
10. [Масштабирование и webhook-режим](#масштабирование-и-webhook-режим)
11. [Тесты](#тесты)
12. [Ограничения и важные замечания](#ограничения-и-важные-замечания)
13. [Диагностика](#диагностика)

---

## Архитектура

```
Telegram update
      │
      ▼
aiogram dispatcher ──► handlers (commands / media)
      │                        │
      │                        ├─ валидация расширения и размера
      │                        ├─ дедупликация file_unique_id + кэш 24 ч
      │                        └─ запись Task в PostgreSQL (режим фиксируется)
      ▼
RedisQueue (sorted sets: stt:queue / stt:active, атомарный admit-скрипт)
      │  максимум GLOBAL_TRANSCRIPTION_CONCURRENCY задач одновременно
      ▼
TaskWorker (WORKER_CONCURRENCY корутин)
      ├─ скачивание файла (RedisSemaphore: MAX_CONCURRENT_DOWNLOADS)
      ├─ FFprobe-валидация, извлечение аудио (RedisSemaphore: MAX_CONCURRENT_FFMPEG)
      ├─ нарезка на куски с overlap
      ├─ GeminiService (RedisSemaphore: GEMINI_MAX_CONCURRENCY, retry/backoff)
      ├─ склейка сегментов, нормализация спикеров, форматирование
      └─ отправка TXT + до 3 сообщений с текстом
      ▼
FastAPI (health/readiness/admin) + StaleJobReaper (восстановление зависших задач)
```

Ключевые каталоги:

| Путь | Назначение |
|---|---|
| `app/bot/` | фабрика бота, middleware, handlers, клавиатуры |
| `app/core/` | конфиг, логирование, исключения, константы и тексты |
| `app/services/` | медиа (FFmpeg), Gemini, транскрипция, форматирование, нотификатор |
| `app/workers/` | обработчик задач и reaper зависших задач |
| `app/database/` | async SQLAlchemy: модели, сессии, репозиторий |
| `app/queue/` | Redis-очередь и распределённые семафоры |
| `app/utils/` | файловый менеджер, работа с текстом |
| `app/main.py` | запуск polling/webhook + воркеров + API, graceful shutdown |
| `tests/` | unit/integration тесты (SQLite + fakeredis) |

---

## Быстрый старт (Docker)

Требуется Docker Engine 24+ и Docker Compose v2.

```bash
cp .env.example .env
# отредактируйте .env: BOT_TOKEN, GEMINI_API_KEY, ADMIN_API_TOKEN
docker compose up -d --build
docker compose logs -f bot
```

Поднимаются три сервиса: `postgres:16`, `redis:7` и сам бот. Схема БД создаётся при
старте (для больших инсталляций подключите Alembic).

Проверка:

```bash
curl http://localhost:8080/healthz
curl http://localhost:8080/readyz
curl -H "X-Admin-Token: $ADMIN_API_TOKEN" http://localhost:8080/admin/stats
```

Остановка: `docker compose down` (данные остаются в volumes `pg-data`, `redis-data`).

---

## Локальный запуск (Windows / Linux)

### 1. Python и FFmpeg

- Python **3.12+**.
- FFmpeg и FFprobe в `PATH` (проверка: `ffmpeg -version`, `ffprobe -version`).

Windows (winget):

```powershell
winget install Gyan.FFmpeg
# новый терминал, затем:
ffmpeg -version
```

Если FFmpeg не в `PATH`, укажите абсолютные пути в `.env`:

```dotenv
FFMPEG_BINARY=C:\Users\User\AppData\Local\Microsoft\WinGet\Links\ffmpeg.exe
FFPROBE_BINARY=C:\Users\User\AppData\Local\Microsoft\WinGet\Links\ffprobe.exe
```

### 2. PostgreSQL и Redis

Проще всего — только инфраструктура через Docker:

```bash
docker compose up -d postgres redis
```

Либо используйте локальные установки и поправьте `DATABASE_URL` / `REDIS_URL`.
Для быстрой проверки без PostgreSQL можно задать
`DATABASE_URL=sqlite+aiosqlite:///./data/local.db` (не для production).

### 3. Виртуальное окружение

Windows (PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
```

Linux/macOS:

```bash
python3.12 -m venv .venv
.venv/bin/pip install -U pip
.venv/bin/pip install -r requirements-dev.txt
cp .env.example .env
```

Заполните `.env` (минимум `BOT_TOKEN`, `GEMINI_API_KEY`, `GEMINI_MODEL`,
`ADMIN_API_TOKEN`).

### 4. Запуск

```powershell
.\.venv\Scripts\python.exe -m app.main
```

```bash
.venv/bin/python -m app.main
```

Проверка синтаксиса/импортов:

```powershell
.\.venv\Scripts\python.exe -c "import app.main; print('ok')"
```

---

## Переменные окружения

Полный список с комментариями — в `.env.example`. Главное:

| Переменная | По умолчанию | Описание |
|---|---|---|
| `BOT_TOKEN` | — | токен от @BotFather (обязателен) |
| `GEMINI_API_KEY` | — | ключ Google AI Studio (обязателен) |
| `GEMINI_MODEL` | — | имя модели, только из `.env` (обязательно) |
| `GEMINI_PROMPT` / `GEMINI_PROMPT_FILE` | встроенный | свой промпт целиком или файл |
| `GEMINI_MAX_CONCURRENCY` | `5` | параллельные запросы к Gemini |
| `GLOBAL_TRANSCRIPTION_CONCURRENCY` | `5` | глобальный лимит одновременных задач |
| `WORKER_CONCURRENCY` | `5` | число корутин-обработчиков в контейнере |
| `MAX_CONCURRENT_DOWNLOADS` | `3` | параллельные скачивания из Telegram |
| `MAX_CONCURRENT_FFMPEG` | `2` | параллельные процессы FFmpeg |
| `CHUNK_DURATION_SECONDS` | `600` | длина куска длинной записи |
| `CHUNK_OVERLAP_SECONDS` | `1.0` | перекрытие кусков (защита от обрыва фраз) |
| `MERGE_GAP_SECONDS` | `1.5` | склейка соседних реплик одного спикера |
| `MAX_FILE_SIZE_MB` | `500` | локальный лимит размера файла |
| `MAX_AUDIO_DURATION_SECONDS` | `21600` | максимальная длительность (6 ч) |
| `TELEGRAM_MAX_DOWNLOAD_MB` | `20` | лимит Bot API на скачивание (≤ 20) |
| `STORAGE_DIR` | `./data` | временные файлы и транскрипты |
| `DATABASE_URL` | `postgresql+asyncpg://…` | PostgreSQL (asyncpg) |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis (очередь и лимиты) |
| `ADMIN_API_TOKEN` | — | токен для `/admin/*`; без него админка закрыта |
| `WEBHOOK_BASE_URL` | пусто | включает webhook-режим (нужен HTTPS) |
| `WEBHOOK_SECRET_TOKEN` | — | обязателен ≥ 16 символов в webhook-режиме |
| `LOG_LEVEL`, `LOG_JSON` | `INFO`, `true` | структурированные логи (JSON) |

`BOT_TOKEN` и `GEMINI_API_KEY` — `SecretStr`: значения не попадают ни в логи, ни в
`repr` настроек.

---

## Команды бота

| Команда | Действие |
|---|---|
| `/start` | приветствие, режим по умолчанию |
| `/help` | форматы, лимиты, как пользоваться |
| `/status` | текущая задача, позиция в очереди, режим |
| `/cancel` | отменить ожидающую или активную задачу |
| `/mode` | показать режим и inline-клавиатуру |
| `/withtime` | включить режим с таймкодами |
| `/default` | включить режим без таймкодов |

Поддерживаемые контейнеры:

- аудио: MP3, WAV, M4A, AAC, OGG, FLAC, OPUS (а также OGA, WMA);
- видео: MP4, MOV, MKV, WEBM, AVI (а также M4V, MPEG, MPG, TS) — обрабатывается
  **только аудиодорожка**.

Файл можно отправить как «аудио», «видео», «голосовое» или документом с известным
расширением. Ответ бота:

1. одно статус-сообщение, которое редактируется по этапам (загрузка → извлечение
   аудио → транскрипция с прогрессом → форматирование);
2. `.txt` документ;
3. до 3 текстовых сообщений с фрагментами транскрипции (удобно копировать с телефона).

Ошибки, отмена, превышение лимитов и таймауты приходят понятным сообщением на
узбекском языке.

---

## Режимы транскрипции

**Default** — только спикеры и текст:

```
Yig‘ilish transkripsiyasi

So‘zlovchi 1:
Assalomu alaykum, hurmatli hamkasblar.

So‘zlovchi 2:
Vaalaykum assalom. Bugun uchta masala bor.
```

**WithTime** — с таймкодами `[HH:MM:SS]`:

```
Yig‘ilish transkripsiyasi (WithTime)

[00:00:05] So‘zlovchi 1:
Assalomu alaykum, hurmatli hamkasblar.
```

- Режим хранится в таблице `users` и переживает перезапуск.
- В момент отправки файла режим **фиксируется в задаче**: если переключить режим,
  пока файл ещё в очереди, результат не изменится.
- Спикеры нормализуются к `So‘zlovchi N` (разные подписи Gemini → один спикер).

---

## Очередь и конкурентность

- `RedisQueue` использует два sorted set: `stt:queue` (ожидание) и `stt:active`
  (выполняется). Приём задачи — один атомарный Lua-скрипт: проверка лимита,
  перенос из очереди в active. Поэтому лимит 5 соблюдается даже при нескольких
  контейнерах с общим Redis.
- Порядок — FIFO по времени постановки; при освобождении слота берётся первый.
- Дополнительно ограничиваются скачивания, FFmpeg и запросы к Gemini —
  распределёнными семафорами (`app/queue/limits.py`) с TTL, чтобы слоты
  освобождались после падения процесса.
- На пользователя по умолчанию одна активная задача (`MAX_ACTIVE_TASKS_PER_USER`).
- Повторная отправка того же файла (`file_unique_id`) не создаёт дубль; готовая
  транскрипция кэшируется на 24 часа (`TRANSCRIPTION_CACHE_TTL_SECONDS`).
- `/cancel` для ожидающей задачи удаляет её из очереди; для активной — выставляет
  флаг отмены, который проверяется между кусками и при FFmpeg-операциях.
- `StaleJobReaper` возвращает в очередь задачи, чей worker умер (heartbeat в Redis
  старше `QUEUE_STALE_AFTER_SECONDS`).

---

## Длинные записи

1. FFprobe определяет длительность и наличие аудиопотока.
2. Аудио извлекается/нормализуется в **FLAC 16 kHz mono** (одинаковый вход для
   модели, меньший размер).
3. `plan_segments()` режет запись на куски по `CHUNK_DURATION_SECONDS` с перекрытием
   `CHUNK_OVERLAP_SECONDS`; последний кусок не отбрасывается, даже если он короче
   минимального.
4. Куски обрабатываются **последовательно** (стабильные спикеры и порядок).
5. `merge_chunk_segments()`:
   - отбрасывает полные дубли сегментов из зоны перекрытия;
   - обрезает повторённый текстовый префикс на стыке;
   - сдвигает локальные таймкоды на смещение куска;
   - склеивает соседние реплики одного спикера при паузе < `MERGE_GAP_SECONDS`.
6. Таймкоды в WithTime соответствуют исходной записи.

Для кусков больше `GEMINI_INLINE_MAX_BYTES` используется Files API (загрузка →
ожидание `ACTIVE` → запрос → удаление файла).

---

## HTTP API и мониторинг

| Метод | Путь | Доступ |
|---|---|---|
| `GET` | `/healthz` | без авторизации |
| `GET` | `/readyz` | без авторизации (БД, Redis, worker) |
| `GET` | `/admin/stats` | `X-Admin-Token` |
| `GET` | `/admin/tasks/{id}` | `X-Admin-Token` |
| `POST` | `/admin/tasks/{id}/cancel` | `X-Admin-Token` |
| `POST` | `/telegram/webhook` | только в webhook-режиме, секрет Telegram |

Админка полностью отключена, если `ADMIN_API_TOKEN` не задан. Сравнение токена —
`secrets.compare_digest`.

---

## Масштабирование и webhook-режим

- **Long polling** (по умолчанию) допускает только один процесс на токен.
- Для нескольких контейнеров включите webhook:

```dotenv
WEBHOOK_BASE_URL=https://bot.example.com
WEBHOOK_PATH=/telegram/webhook
WEBHOOK_SECRET_TOKEN=<32+ случайных символа>
```

и поставьте перед контейнерами reverse proxy с TLS (nginx, Caddy, Traefik).
Очередь и все лимиты уже распределённые — экземпляры можно масштабировать
горизонтально.

В `docker-compose.yml` есть профиль `ha` со вторым контейнером:

```bash
docker compose --profile ha up -d --build
```

Используйте его только вместе с webhook-режимом и балансировщиком.

---

## Тесты

Тесты не требуют Docker, PostgreSQL или реального Gemini: используются
`sqlite+aiosqlite` и `fakeredis[lua]`, FFmpeg — настоящий (генерирует тестовые
файлы). Сетевые вызовы Gemini и Telegram замоканы.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
```

Покрыто:

- команды `/start`, `/help`, `/status`, `/cancel`, `/mode`, `/default`, `/withtime`;
- валидация аудио/видео, отсутствие аудиопотока, битые файлы, лимит длительности;
- извлечение аудио из видео, нарезка длинного файла, отсутствие потерь на границах;
- парсинг JSON Gemini (включая code fence и строковые таймкоды), retry/backoff,
  quota-ошибки, невалидный JSON;
- склейка сегментов, дедупликация перекрытий, сдвиг таймкодов, оба режима;
- очередь: лимит 5 и ожидание шестого, FIFO, идемпотентность, отмена, requeue,
  восстановление «протухших» слотов, общий лимит для двух экземпляров;
- нагрузочный сценарий: 6 одновременных пользователей, пик ≤ 5, шестой ждёт;
- end-to-end прохождение задачи (аудио и видео) с очисткой временных файлов;
- API: health/ready, авторизация админки, отмена задачи, webhook-секрет.

Запуск только нагрузочного теста:

```powershell
.\.venv\Scripts\python.exe -m pytest -q -k load
```

---

## Ограничения и важные замечания

- **20 MB** — лимит публичного Telegram Bot API на скачивание файла ботом. Для
  больших записей нужен локальный Bot API server; в проекте лимит проверяется
  заранее (`TELEGRAM_MAX_DOWNLOAD_MB`).
- `MAX_FILE_SIZE_MB` (500) — дополнительный локальный предохранитель.
- **Gemini API key**: ключ должен быть выпущен в
  <https://aistudio.google.com/apikey>. Ключи вида `AQ.…` могут быть токенами
  другого типа и не подойти для `generateContent`; при ошибке `401/403`
  перевыпустите ключ. Значение хранится только в `.env` и не логируется.
- **Модель**: имя передаётся только через `GEMINI_MODEL`. Список доступных моделей
  зависит от проекта/ключа. Проверенные на момент разработки:
  `gemini-3.5-flash-lite`, `gemini-3.5-flash`. Устаревшие
  (`gemini-2.5-flash`, `gemini-3-flash-lite`) могут вернуть `404 NOT_FOUND`.
  Проверить свою модель:

  ```powershell
  .\.venv\Scripts\python.exe -c "from app.core.config import get_settings; print(get_settings().gemini_model)"
  ```

- Gemini не является диаризатором в строгом смысле: спикеры определяются моделью
  и нормализуются эвристически. Для записей с сильным наложением речи качество
  разделения ниже.
- Для production включите Alembic вместо `create_all` и внешний reverse proxy с
  TLS.
- Не коммитьте `.env`: он содержит реальные токены. Ротация токена в @BotFather
  немедленно отзывает старый.

---

## Диагностика

| Симптом | Причина / решение |
|---|---|
| `ffmpeg not found` | FFmpeg не в `PATH`; задайте `FFMPEG_BINARY`/`FFPROBE_BINARY` |
| `401/403` от Gemini | неверный ключ или ключ без доступа к модели |
| `404 NOT_FOUND` от Gemini | модель недоступна аккаунту; смените `GEMINI_MODEL` |
| `429 RESOURCE_EXHAUSTED` | квота; уменьшите `GEMINI_MAX_CONCURRENCY`, включите retry |
| Бот молчит | проверьте `docker compose logs bot`, `/readyz`, валидность `BOT_TOKEN` |
| «Fayl juda katta» | файл > 20 MB (Bot API) или `MAX_FILE_SIZE_MB` |
| Задача «висит» | смотрите heartbeat/reaper; при падении worker задача вернётся в очередь |
| `Conflict: terminated by other getUpdates` | запущено два polling-экземпляра: оставьте один или включите webhook |

Логи структурированные (`LOG_JSON=true`), с корреляцией по задаче и пользователю;
секреты маскируются.
