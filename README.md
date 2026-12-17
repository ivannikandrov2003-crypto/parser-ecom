# parser-ecom

Self-hosted news pipeline: collects fresh e-commerce news from RSS, public HTML sections and Telegram channels, classifies them with GigaChat, removes duplicates via Elasticsearch BM25, stores everything in PostgreSQL and serves a web feed. Processed news is also published to a Telegram channel and optionally emailed as a digest.

## Quick start

Requires Docker. Create `.env` from `.env.example` and set `GIGACHAT_CLIENT_ID`, `GIGACHAT_CLIENT_SECRET` (and `GIGACHAT_SCOPE` if needed) for classification.

```sh
docker compose up -d --build
docker compose ps -a
```

Open the [feed](http://127.0.0.1:8000/) and press "Refresh". The first collection also starts automatically.

## Commands

All Compose commands run from the project directory.

```sh
# Lifecycle
docker compose up -d --build
docker compose ps -a
docker compose down

# Logs (services: parser, ai, telegram, email, cleanup)
docker compose logs -f parser ai telegram email cleanup

# Manual one-shot collection
docker compose exec parser python bot.py

# TDLib authorization for Telegram channel collection
docker compose stop parser
docker compose run --rm --no-deps parser python -m app.sources.telegram_input
docker compose up -d parser

# Telegram delivery check (getMe only, no publishing)
docker compose stop telegram
docker compose run --rm --no-deps --build telegram python -m app.delivery.telegram_vpn
docker compose up -d telegram
```

Local (non-Docker) entry points:

```sh
python bot.py                              # one-shot collection
python -m app.pipeline.collection          # collection scheduler loop
python -m app.ai.ai_worker                 # classification + search queue
python -m app.delivery.telegram_worker     # Telegram publisher
python -m app.delivery.email_worker        # email digest
python -m app.maintenance.cleanup_worker   # retention cleanup
python -m app.core.database                # apply migrations
python -m app.pipeline.source_audit --all-routes   # check sources without DB writes
```

If Docker Hub is unreachable, build via a mirror:

```sh
APP_PYTHON_IMAGE=mirror.gcr.io/library/python:3.14-slim \
POSTGRES_IMAGE=mirror.gcr.io/library/postgres:17 docker compose up -d --build
```

## Configuration

Everything is configured via `.env` (see `.env.example`):

- **App**: `APP_PORT`, `LOG_LEVEL`, `ADMIN_USERNAME`, `ADMIN_PASSWORD`
- **AI**: `GIGACHAT_CLIENT_ID`, `GIGACHAT_CLIENT_SECRET`, `GIGACHAT_SCOPE`, `AI_POLL_SECONDS`
- **Telegram delivery**: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID`, `PROXY_URL`/`TELEGRAM_PROXY`, `TELEGRAM_VPN_MODE` and `TELEGRAM_VPN_*` timeouts
- **Telegram collection (TDLib)**: `TDLIB_API_ID`, `TDLIB_API_HASH`, `TDLIB_SESSION_DIR`
- **Email**: `EMAIL_SENDER`, `EMAIL_PASSWORD`, `EMAIL_RECIPIENT`, `SMTP_SERVER`, `SMTP_PORT`
- **Pipeline tuning**: `REFRESH_INTERVAL_MINUTES`, `NEWS_RETENTION_DAYS`, `NEWS_DUPLICATE_SCORE`, `NEWS_DUPLICATE_MIN_MATCHES`, `NEWS_MAX_KEYWORDS`, `NEWS_SEARCH_INDEX`

Sources (RSS feeds, HTML sections, Telegram channels) and e-commerce keywords live in `config.py`.

## API

- `GET /api/news?limit=20&offset=0` — unique processed news, newest first
- `GET /api/news/{id}` — one news item
- `POST /api/refresh` — queue a collection (`202`)
- `GET /api/refresh` — collection, AI queue and Telegram status
- `GET /docs` — FastAPI documentation

## Admin panel

`/admin/` shows collection state, source count, recent news and comments, and can queue a collection. Set `ADMIN_PASSWORD` to enable it (`ADMIN_USERNAME` overrides the `admin` login). Auth is HTTP Basic against PostgreSQL — no Redis needed; use HTTPS when exposed.

Admins create editor profiles at `/admin/editors`. Editors sign in at `/admin/` and can edit the title and text of published news at `/admin/feed/`; edits appear in the public feed.

## Telegram delivery

Add the bot as a channel admin with posting rights, then set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHANNEL_ID` (`@username` or negative numeric ID) and run `docker compose up -d --build`.

By default `TELEGRAM_VPN_MODE=off`: the worker uses `PROXY_URL` (falling back to `TELEGRAM_PROXY`) without VPN profiles, e.g. `PROXY_URL=socks5://user:password@proxy.example.com:1080`. URL-encode special characters in credentials. With both empty, the connection is direct. Over HTTP/SOCKS5 the worker verifies Telegram with `getMe` at startup and after network errors; while the check fails it does not take records from the queue.

Only unique processed news published by sources within the last 24 hours is sent. Telegram records `telegram_message_id` and sets `is_posted=true` after confirmation. Unconfirmed sends stay flagged for manual review instead of risking duplicates.

### MTProxy

A `https://t.me/proxy?server=…&port=…&secret=…` or `tg://proxy?…` link in `PROXY_URL` switches delivery to MTProto via Telethon (16-byte hex secrets, `dd` prefix supported; fake-TLS `ee` links are not). Set `API_ID`/`API_HASH` from [my.telegram.org](https://my.telegram.org/apps), or reuse `TDLIB_API_ID`/`TDLIB_API_HASH`. There is no direct-connection fallback. Check sign-in without publishing via the `app.delivery.telegram_vpn` command above.

### On-demand VPN

1. Put provider configs in `vpn/`, copy `vpn/profiles.example.json` to `vpn/profiles.json` and list file names with priorities. Supported profiles: VLESS (`.vless` link or Xray `.json`), WireGuard (`.conf`), OpenVPN client (`.ovpn`). Profiles and secrets are git- and build-context-excluded; the directory is mounted read-only.
2. Set in `.env` (on Linux/macOS `COMPOSE_FILE` picks up the VPN overlay; with an explicit `-f` pass both files in order):

```dotenv
COMPOSE_FILE=docker-compose.yml:docker-compose.vpn.yml
TELEGRAM_VPN_MODE=on_demand
TELEGRAM_VPN_IDLE_TIMEOUT=60
TELEGRAM_VPN_CONNECT_TIMEOUT=20
TELEGRAM_VPN_HEALTHCHECK_INTERVAL=30
TELEGRAM_VPN_MAX_RETRIES=3
TELEGRAM_VPN_FAIL_CLOSED=true
TELEGRAM_VPN_COOLDOWN=120
TELEGRAM_VPN_DNS=1.1.1.1
```

3. Apply with `docker compose up -d --build`; after profile changes `docker compose restart telegram` is enough. Watch `docker compose logs -f telegram`.

Only the `telegram` container gets `NET_ADMIN` and `/dev/net/tun`; do not use host networking. In `on_demand` mode env proxies are ignored and `FAIL_CLOSED=true` is required: with an empty profile list or all profiles failing, nothing is sent. News admitted with `telegram_vpn_pending=true` survives the 24h window until handled. If logs show `WireGuard handshake missing`, check the server's UDP port, keys and Endpoint; if the handshake happened but `TunnelDNSError` appears, check DNS and the profile's AllowedIPs.

## Email digest

Set `EMAIL_SENDER`, `EMAIL_PASSWORD` (an app password for Yandex) and `EMAIL_RECIPIENT`; defaults are `smtp.yandex.ru:587` with STARTTLS (`SMTP_SERVER`/`SMTP_PORT` to override). At the start of each hour the `email` worker mails a digest of `raw_news` matched by the configured keywords, with sources, links and full article text, then marks `email_sent_at`. SMTP failures retry after a minute.

## Collection sources

`config.py` defines RSS feeds (`SOURCES`), public HTML news sections (`HTML_SOURCES`, with `PLAYWRIGHT_SOURCES` rendered via Chromium/Playwright) and public Telegram channels (`TELEGRAM_INPUT_CHANNELS`). Each source tries its routes in order: RSS → HTML → Playwright, TDLib → public web preview.

For Telegram channels the collector uses TDLib when authorized (authorize once with `python -m app.sources.telegram_input`; the session persists in `~/.local/state/parser-ecom/tdlib` or the `tdlib-session` volume). The public web preview is the fallback. Locally install Chromium with `python -m playwright install chromium`; set `PLAYWRIGHT_CHROMIUM_EXECUTABLE` to reuse an existing browser.

To audit sources without touching the database:

```sh
python -m app.pipeline.source_audit --all-routes
```

It prints one JSON line per source; `within_24h` shows whether a checked publication falls inside the normal 24-hour collection window.

## Publication format

The GigaChat summary starts with the event itself, usually 1–3 sentences. The feed appends the source name linked to the article; original footnotes are listed below; the last line is the channel signature (`TELEGRAM_CHANNEL_NAME`/`TELEGRAM_CHANNEL_USERNAME`). The copy button produces formatted text for editors that accept rich text.

## Storage and deduplication

- The parser collects every `REFRESH_INTERVAL_MINUTES` (default 30) from the start of the last run, manual or automatic; a new pass waits for a running one. Both manual and scheduled collection accept publications from the last 24 hours by publication date.
- A plain HTTP fetch has a 5-second timeout; Playwright waits separately for page load and content.
- On HTTP 429 the feed is deferred until `Retry-After` (or 30 minutes). When an article is unavailable, sources in `RSS_EXCERPT_SOURCES` may keep the RSS excerpt, marked "По анонсу RSS" in the feed. The Izvestia feed is read via the system `curl` bundled in the image.
- Classification: GigaChat returns a JSON-schema response with topic verdict, summary and keywords. The first malformed response marks the item "requires review". The AI worker retries after temporary errors; logs include the item id, finish reason and token usage.
- Dedup: before inserting into `news` and when re-indexing after a failure, the worker compares against accepted news published within ±48 hours — identical summaries or normalized titles of 3+ words are duplicates; similar titles need ≥5 shared words, ≥2 shared adjacent word pairs, Dice ≥ 0.70 and ≥2 shared words of length ≥4 in the summaries, with digit/negation mismatches excluded. Otherwise Elasticsearch BM25 over GigaChat keywords decides (`NEWS_DUPLICATE_SCORE`, `NEWS_DUPLICATE_MIN_MATCHES`).
- A unique news item appears in the feed only after confirmed indexing. PostgreSQL keeps separate index/delete jobs in `search_outbox`; retries back off per job while new articles stay `checked=false` until verified. Cleanup runs hourly: unique news is kept 30 days from creation, free source items 30 days from receipt, and a source referenced by a unique news item is kept until that item is deleted.
