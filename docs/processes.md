# Процессы системы parser-ecom

Описание всех фоновых процессов, веб-приложения и потока данных. Кодовая база — один Docker-образ (`parser-ecom-app`), из которого запускаются разные команды.

## Общая схема

```
Источники (RSS / HTML / Telegram-каналы)
        │  parser (app/backend/collection.py)
        ▼
   raw_news ──────────────► ai (app/ai/ai_worker.py + app/backend/search.py)
   (исходники)             GigaChat классифицирует, ищет дубликаты
        │                          │
        │                          ▼
        │                       news ──► app (FastAPI, веб-лента + админка)
        │                          │        ▲
        │                          │        │ реакции, копирования, правки
        │                          ▼        │
        │                    telegram (публикация в канал)
        │                    email (почасовой дайджест)
        │                          │
        ▼                          ▼
   cleanup (удаление старше 30 дней)
```

PostgreSQL — единое хранилище и точка координации: все процессы синхронизируются через advisory locks и таблицу `collection_job`. Elasticsearch используется только для поиска дубликатов.

## Структура модулей

- `app/ai/` — настройки (`settings.py`), промпты (`prompts.py`), GigaChat-клиент, классификация и форматирование AI-результатов.
- `app/backend/` — FastAPI-приложение, админка, сбор источников, поиск/дедупликация и фоновые воркеры Telegram/email/cleanup.
- `app/database/` — подключения к PostgreSQL и SQL-миграции.
- `app/frontend/` — статические файлы и Jinja-шаблоны.
- `app/shared/` — общие доменные утилиты (`footnotes`, `news_quality`).

## Сервисы Docker Compose (`docker-compose.yml`)

| Сервис | Команда | Назначение |
|---|---|---|
| `postgres` | образ `postgres:17` | База данных `news`, роли `news_web`, `news_parser`, `news_ai`, `news_cleanup` создаются `docker/postgres-roles.sql` |
| `migrate` | `python -m app.database` | Применяет SQL-миграции из `app/database/migrations/`, один раз перед стартом остальных |
| `app` | uvicorn (Dockerfile) | Веб-лента, API, админ-панель на порту 8000 |
| `parser` | `python -m app.backend.collection` | Сбор исходных новостей |
| `ai` | `python -m app.ai.ai_worker` | Классификация GigaChat + дедупликация через Elasticsearch |
| `telegram` | `python -m app.backend.telegram_worker` | Публикация в Telegram-канал |
| `email` | `python -m app.backend.email_worker` | Почасовая email-рассылка |
| `cleanup` | `python -m app.backend.cleanup_worker` | Удаление данных старше 30 дней |
| `elasticsearch` | образ `elasticsearch:8.19` | Индекс `ecom-keywords-v1` для дедупликации |

`docker-compose.vpn.yml` добавляет контейнеру `telegram` `NET_ADMIN` и `/dev/net/tun` для VPN-профилей. `docker-compose.local.yml` открывает Elasticsearch на `127.0.0.1:9200`.

---

## 1. Миграции (`app/database/__init__.py`)

- `python -m app.database` — точка входа сервиса `migrate`.
- Берёт advisory lock `MIGRATION_LOCK`, создаёт `schema_migrations`, применяет все `app/database/migrations/*.sql` по порядку, отмечает применённые.
- Миграция `005_source_footnotes.sql` дополнительно запускает `backfill_source_footnotes` — разбор сносок со звёздочками для уже собранных статей.
- Все остальные сервисы зависят от `migrate` (`service_completed_successfully`).

## 2. Веб-приложение (`app/backend/main.py`, `app/backend/routes.py`, `app/backend/admin.py`)

FastAPI-приложение. Статика — `app/frontend/static`, шаблоны — `app/frontend/templates`.

### Публичные эндпоинты (`app/backend/routes.py`)

- `GET /` и `GET /api/news` — лента: `news` ⨝ `raw_news` с `checked=true`, сортировка по `published_at DESC`, курсорная пагинация по 12 карточек (`before_time`/`before_url`).
- `GET /api/news/{id}` — одна новость.
- `POST /api/news/{id}/reactions` — лайк/дизлайк. `vote_key` (UUID) — ключ браузера; поддерживается `legacy_reaction` для старых клиентов. Транзакция с `FOR UPDATE` сериализует изменение счётчиков `news.likes`/`dislikes`. Записи в `news_reactions`.
- `POST /api/news/{id}/events` — счётчики `copies` и `source_clicks` (с проверкой Origin).
- `GET /api/refresh` — состояние `collection_job` и очередей AI/поиска (`QUEUE_STATS`).
- `GET /healthz` — проверка PostgreSQL для healthcheck Compose.

Карточка ленты (`NewsCard` в `app/backend/models.py`) собирается из `COALESCE(n.editor_title, r.header)` — редакторская правка заголовка перекрывает исходный. Текст проходит `attach_footnotes` — сноски из оригинала подставляются в выжимку.

### Админ-панель (`app/backend/admin.py`, монтируется на `/admin` при заданном `ADMIN_PASSWORD`)

HTTP Basic (`ADMIN_USERNAME`/`ADMIN_PASSWORD`, `compare_digest`).

- `GET /admin/` — дашборд: состояние сбора, очереди, счётчики, 10 последних новостей.
- `GET /admin/feed/` — та же лента с возможностью редактирования.
- `PATCH /admin/news/{id}` — правка заголовка/текста. Оптимистичная блокировка через `edit_version`: конфликт версий → 409. Сохраняет `editor_title` (NULL, если совпадает с оригиналом), `text`, инкремент `edit_version`.
- `POST /admin/collect` — ставит `collection_job.state='queued'` (через `queue_collection`, если не `running`/`queued`).
- `GET /admin/popularity/` — рейтинги по метрикам `reactions/likes/dislikes/copies/source_clicks` для новостей и источников (GROUPING SETS, топ-10).

Все изменяющие запросы проверяют `Origin` (`require_same_origin`).

## 3. Сборщик (`app/backend/collection.py`, сервис `parser`)

Главный цикл: `run()` → `run_once()` каждые 5 секунд проверяет, не пора ли собирать.

### Условия запуска (`run_once`)

- Advisory lock `COLLECTION_LOCK` — только один сборщик.
- Сбор идёт, если: `force=True` (ручной запуск через `bot.py`/`python -m app.backend.pipeline`), прошёл `REFRESH_INTERVAL_MINUTES` (30 мин) от `started_at`, или `collection_job.state` = `queued`/`running`.
- При старте: `state='running'`, `started_at=now()`; по завершении `done`/`failed` + `result` (JSON со статистикой `CollectionResult`).

### Сбор по источникам (`collect`)

Источники задаются в `config.py`: `SOURCES` (RSS), `HTML_SOURCES` (новостные разделы), `TELEGRAM_INPUT_CHANNELS` (Telegram). `source_routes()` (`app/backend/source_input.py`) строит для каждого источника упорядоченные маршруты:

- `rss` — `get_source_updates` из `app/backend/parser.py` (RSS/Atom через `curl_cffi` с имитацией Chrome, либо системный `curl` для `RSS_STANDARD_HTTP_SOURCES` — «Известия»).
- `html` — `get_html_updates` (`app/backend/web_sources.py`): парсит страницу раздела, ищет ссылки по regex-шаблону пути, извлекает даты из JSON-LD/`<time>`/текста.
- `playwright` — то же через headless Chromium (для JS-сайтов из `PLAYWRIGHT_SOURCES`), не более 2 параллельно.
- `tdlib` — история публичного канала через TDLib (`app/backend/telegram_input.py`), требует авторизованной сессии.
- `telegram-web` — публичный веб-превью `t.me/s/<канал>` как запасной способ.

Маршруты перебираются по порядку до первого, давшего статьи или дубликаты. Параллелизм — семафор на 4 источника.

### Фильтры и запись (`collect_route`)

- Пропуск, если `rss_retry_after` содержит `retry_at > now()` (отложено после HTTP 429).
- Только публикации за последние 24 часа по `published_at`; записи без даты пропускаются (кроме html/playwright, где дата может быть в теле).
- Дедупликация по URL: `SELECT 1 FROM raw_news WHERE source = url` + `ON CONFLICT (source) DO NOTHING`.
- Текст статьи: `prepare_article` — сначала `entry.body` (Telegram), иначе скачивание страницы и извлечение через `articleBody` из JSON-LD или trafilatura; при неудаче — RSS-анонс для `RSS_EXCERPT_SOURCES` (пометка `is_feed_excerpt`).
- `extract_footnotes` (`app/shared/footnotes.py`) извлекает сноски со звёздочками из текста/HTML → `source_footnotes` (jsonb).
- Вставка в `raw_news`: `header, text, source (URL), source_name, published_at, is_feed_excerpt, source_footnotes`.

### Утилиты парсинга

- `app/backend/parser.py` — загрузка страниц (`curl_cffi`, таймаут 5 с), разбор RSS/Atom, `parse_date` (ISO/RFC-2822), `FetchError` с `retry_at` для 429.
- `web_sources.py` — `browser_page` (Playwright), `html_entries` (ссылки+даты), `article_date`, `html_date` (русские месяцы, московское время).
- `telegram_input.py` — класс `TDLib` (tdjson): авторизация (`python -m app.backend.telegram_input`, интерактивно), `getChatHistory` до cutoff, `getMessageLink`; `preview_articles` для `t.me/s/`; сессия в `TDLIB_SESSION_DIR` (в Docker — том `tdlib-session`).

## 4. AI-воркер (`app/ai/ai_worker.py`, сервис `ai`)

Два параллельных цикла (`asyncio.gather`): `classify_next` (GigaChat) и `sync_next` (Elasticsearch). Оба крутятся в `run_queue` с паузой `AI_POLL_SECONDS` (5 с) при пустой очереди.

### Классификация (`classify_next`)

1. `claim` — `FOR UPDATE SKIP LOCKED` забирает один `raw_news` с `NOT checked`, `classification_failed_at IS NULL`, `next_attempt_at <= now()`, `ai_summary IS NULL`; ставит `claim_token`, `claim_until = now()+10 мин`, `attempts+1`.
2. `giga.classify(header, text, is_feed_excerpt)` — синхронный вызов GigaChat в `asyncio.to_thread` (`app/ai/gigachat_client.py`):
   - OAuth-токен кэшируется до истечения (`expires_at`), при 401 — один повтор со свежим токеном.
   - Модель `GigaChat-2` (Lite), `temperature=0.1`, строгая JSON-схема `Classification {is_ecom, text, keywords}`.
   - Системный промпт (`app/ai/prompts.py`): отбор e-commerce (3 случая `is_ecom=true`), выжимка для Telegram 80–300 знаков, 1–`NEWS_MAX_KEYWORDS` ключевых фраз. Подсказки тематики `topic_hints` — совпадения `ECOM_TOPIC_KEYWORDS` в заголовке/тексте.
   - Временные ошибки (сеть, 408/429/5xx) — retry до 3 раз с backoff; 402 — ошибка лимита.
   - `GigaChatResponseError` (битый JSON, `finish_reason` length/blacklist/error) → `release_for_retry` с `classification_failures+1`; после порога — `classification_failed_at` («Требуют проверки» в админке).
3. `save_classification` — `UPDATE raw_news SET is_ecom, keywords, ai_summary, checked = NOT is_ecom`, сброс claim и счётчиков ошибок. Для нерелевантных `checked=true` сразу — до news они не доходят.

### Дедупликация и индексация (`app/backend/search.py`, `sync_next`)

`search_outbox` — очередь заданий `index`/`reindex`/`delete` с `attempts`/`next_attempt_at`.

- `stage_next` — берёт `raw_news` с `ai_summary IS NOT NULL AND NOT checked`, без строки в `news`, без `reindex`-заданий. `stage_candidate`:
  1. `find_duplicate` — сначала точные/похожие совпадения в PostgreSQL за ±48 ч по `published_at` (одинаковая выжимка, одинаковый заголовок ≥3 слов, `title_score` — коэффициент Дайса ≥0.70 с парами слов и фактами-числами/отрицанием); затем BM25-поиск по `keywords` в Elasticsearch (`min_score=NEWS_DUPLICATE_SCORE`, `minimum_should_match=NEWS_DUPLICATE_MIN_MATCHES`).
  2. Дубликат → `mark_duplicate`: `checked=true`, `duplicate_of_news_id`, `duplicate_score`; если `news` уже была создана — удалить её и поставить `delete` в outbox.
  3. Уникальная → `INSERT INTO news (text=ai_summary, raw_news_id)` + задание `index` в `search_outbox`.
- `index_document` — читает `news`⨝`raw_news`, повторно проверяет дубликат, пишет документ `{news_id, raw_news_id, keywords, created_at}` в индекс `ecom-keywords-v1` (анализатор `russian`), помечает `raw_news.checked=true`, удаляет задание из outbox.
- Ошибки ES — `attempts+1`, экспоненциальный backoff до 15 мин.

### Жизненный цикл новости

`raw_news` (не проверена) → GigaChat → `is_ecom=false` → `checked` (конец) **или** `is_ecom=true` → дедупликация → `news` + индекс ES → `checked=true` → доступна в ленте, API, Telegram, email → cleanup через 30 дней.

## 5. Telegram-публикация (`app/backend/telegram_worker.py`, сервис `telegram`)

Отдельный образ `Dockerfile.telegram-vpn` при `TELEGRAM_VPN_MODE=on_demand`. Цикл `run()` с poll 5 с, advisory lock `TELEGRAM_LOCK`, остановка по SIGTERM/SIGINT.

### Транспорт (`create_bot`)

- `TELEGRAM_VPN_MODE=on_demand` → `VPN` (`app/backend/telegram_vpn.py`): туннели VLESS/WS/gRPC (Xray), WireGuard, OpenVPN из `/vpn/profiles.json`; `Tunnel` (`app/backend/vpn_transport.py`) поднимает туннель `tg0`, Bot API идёт через SOCKS5 `127.0.0.1:10808` с DNS через туннель (только `api.telegram.org`). Профили ранжируются по сбоям/приоритету/латентности, cooldown 120 с, `FAIL_CLOSED=true` обязателен.
- `PROXY_URL=auto` → `ProxyPool` (`app/backend/telegram_proxy_pool.py`): скачивает socks5.txt, bash-скрипт `app/backend/check_telegram_socks5.sh` проверяет прокси (TLS Telegram, ответ 401), выбор быстрейшего, подтверждённого `getMe`. Только для сессии с непустой очередью.
- `PROXY_URL` = ссылка `t.me/proxy?...` → `MTProxyBot` (`app/backend/mtproxy.py`): Telethon MTProto, авторизация бота в памяти, без прямого fallback.
- Иначе HTTP/SOCKS5 прокси через `ProxySession` (`app/backend/telegram_http.py` — трекинг `started` для различения «обрыв до отправки» vs «неизвестный исход») или прямое подключение aiogram.

### Очередь и отправка

- `has_pending` — перед VPN-сессией помечает `telegram_vpn_pending=true` новости, попавшие в 24-часовое окно (они переживают очистку, см. миграцию 011).
- `claim` — `FOR UPDATE SKIP LOCKED` забирает `news` с `r.checked AND r.is_ecom AND NOT is_posted AND telegram_next_attempt_at <= now()`; `READY_FILTER` для pending-записей не требует 24 ч.
- `format_post` — текст + сноски + «, — источник.» + подпись канала (HTML, без превью ссылок).
- `publish_next` — при `needs_check` сначала `getMe`; затем `send_message`. Обработка ошибок:
  - `RetryDelivery`/proxy-ошибки до отправки → `telegram_next_attempt_at = now()+delay` (retry).
  - `TelegramRetryAfter` → повтор через `retry_after`.
  - `TelegramBadRequest` (не chat not found) → запись остаётся `telegram_next_attempt_at=NULL`, `is_posted=false` — «требует проверки» (исход неизвестен, защита от дублей).
  - Успех → `is_posted=true`, `telegram_message_id`, сброс `telegram_vpn_pending`.
- `publish_auto` (ProxyPool) и `publish_via_vpn` (VPN) завершают сессию/пул, когда очередь пуста.

## 6. Email-рассылка (`app/backend/email_worker.py`, сервис `email`)

Цикл раз в 60 с, advisory lock `EMAIL_LOCK`. `publish_digest`:

- Выбирает `raw_news` с `email_sent_at IS NULL`, `published_at` за 24 ч, `created_at` до начала текущего часа (UTC), у которых `header` содержит слово из `KEYWORDS` (`strpos(lower(header), word)`).
- `send_digest` — SMTP (`SMTP_SERVER:SMTP_PORT`, STARTTLS) письмо text+HTML; после подтверждения `email_sent_at=now()` для всех строк. Ошибка SMTP → повтор через минуту.

## 7. Очистка (`app/backend/cleanup_worker.py`, сервис `cleanup`)

Каждый час (`NEWS_CLEANUP_INTERVAL_MINUTES`), advisory lock `SEARCH_LOCK`, одна транзакция:

- `DELETE FROM news` старше `NEWS_RETENTION_DAYS` (30 дней), кроме отложенных VPN-отправок (`telegram_vpn_pending AND NOT is_posted AND telegram_next_attempt_at IS NOT NULL`). Удалённые id → `search_outbox` с `operation='delete'`.
- `DELETE FROM raw_news` старше 30 дней, на которые не ссылается ни одна `news` (и не в claim).
- `news_reactions`, `news_comments` удаляются каскадом вместе с `news`.

## 8. Вспомогательные команды

| Команда | Назначение |
|---|---|
| `bot.py` / `python -m app.backend.pipeline` | Ручной запуск сбора (`run_once(force=True)`) |
| `python -m app.backend.scheduler` | Тот же цикл планировщика (`app/backend/collection.py::main`) |
| `python -m app.backend.telegram_input` | Интерактивная авторизация TDLib и сохранение сессии |
| `python -m app.backend.telegram_vpn` | Проверка Telegram `getMe` через настроенный VPN/прокси без публикации |
| `python -m app.backend.source_audit` | Аудит источников: по строке JSON на источник, `within_24h` |

## 9. Хранилище данных

**PostgreSQL** (основные таблицы):

- `raw_news` — исходники: `header, text, source (UNIQUE URL), source_name, published_at, created_at, checked, is_ecom, keywords, ai_summary, is_feed_excerpt, source_footnotes, classification_*, claim_*, next_attempt_at, attempts, email_sent_at, duplicate_*`.
- `news` — опубликованные карточки: `text` (выжимка), `raw_news_id` UNIQUE, `editor_title`, `edit_version`, `is_posted`, `telegram_*`, `email`-метки в `raw_news`, счётчики `likes/dislikes/views/copies/source_clicks`.
- `news_reactions` — реакции по `vote_key`.
- `news_comments` — комментарии (таблица есть, публичного UI в текущих роутах нет).
- `editor_accounts` — таблица создана миграцией 009, но вход редакторов заменён на единый `ADMIN_PASSWORD`.
- `collection_job` — единственная строка состояния сбора.
- `search_outbox` — очередь заданий Elasticsearch.
- `rss_retry_after` — отложенные источники после HTTP 429.
- `schema_migrations` — применённые миграции.

**Elasticsearch** — индекс `ecom-keywords-v1` (только одобренные новости: `news_id, raw_news_id, keywords, created_at`), для дедупликации; документы живут не дольше 30 дней и удаляются через outbox.

**Файлы/тома**: `postgres-data`, `elasticsearch-data`, `tdlib-session` (сессия TDLib), `vpn/` (профили, монтируется read-only в telegram-контейнер).

## 10. Тесты (`tests/`)

pytest-тесты модулей: `test_admin`, `test_footnotes`, `test_gigachat`, `test_mtproxy`, `test_search`, `test_source_input`, `test_telegram_proxy_pool`, `test_telegram_vpn`, `test_telegram_worker`.
