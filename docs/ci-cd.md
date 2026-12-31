# CI и CD

**Готово:** [workflow CI](../.github/workflows/ci.yml), [проверка запуска](../.github/smoke.sh), выбор готовых образов через Compose и [деплой](../.github/workflows/deploy.yml) после публикации в GHCR. Сервер, каталог релиза и секреты задаёт владелец окружения. Репозиторий не хранит хост, путь установки и ключи.

## Когда запускать деплой

| Событие | Проверки | Публикация в GHCR | Деплой после подключения CD |
| --- | --- | --- | --- |
| PR в `main` | Да | Нет | Нет |
| Группа слияния в очереди GitHub | Да | Нет | Нет |
| Push в `main`, включая merge | Да | После всех проверок | После публикации обоих образов, если `revision` всё ещё вершина `main` |
| Ошибка проверки или публикации | Запуск завершается ошибкой | Возможна частичная публикация | Нет |

## Что проверяет Build and test

1. [Ruff](../.github/quality.sh) проверяет все отслеживаемые файлы Python по [правилам проекта](../ruff.toml). Для новых и изменённых файлов дополнительно выполняется `ruff format --check`. В PR сравнение идёт с базой PR, в очереди слияния с базой группы, в `main` с предыдущим коммитом ветки.
2. Compose проверяет базовую конфигурацию и варианты с локальным и VPN-оверлеями. Buildx собирает основной образ.
3. Внутри этого образа запускается `python -m unittest discover -s tests -v` с Chromium. В логах шага **Run unit tests including Chromium** видны названия тестов и итоговое число.
4. [Проверка запуска](../.github/smoke.sh) поднимает чистую PostgreSQL 17, выполняет миграции, ждёт готовности приложения и проверяет HTTP 204 на `/healthz` и 200 на `/`. Затем CI собирает VPN-образ и запускает `xray version`.
5. [Trivy](../.github/scan.sh) проверяет пакеты ОС и зависимости в обоих образах. Отчёт показывает HIGH и CRITICAL. Проверка падает при CRITICAL с доступным исправлением или ошибке сканера. При обнаружении проблемы обновите пакет или базовый образ и повторите проверку. Остальные находки требуют разбора разработчиками.

В [Dockerfile.telegram-vpn](../Dockerfile.telegram-vpn) Xray 26.11.9 собирается из проверенного по SHA-256 архива с `pion/dtls/v3` 3.1.16. Готовый бинарник этого релиза содержит уязвимую версию 3.1.5. Go нужен только на этапе сборки. При обновлении Xray проверьте результат Trivy перед возвратом к готовому бинарнику.

Реальные отправки сообщений, обращения к GigaChat, VPN-туннель и Elasticsearch в эту проверку не входят.

## Защита main и права

Для `main` включены обязательный PR, актуальность ветки и обязательная проверка **Build and test** от GitHub Actions. Правило действует и для администраторов. Обязательных одобрений ревьюеров нет. Если меняете `jobs.verify.name`, синхронно обновите имя required check в настройках защиты ветки. Задания **Publish to GHCR** и **Deploy to production** на PR пропускаются, их не нужно делать обязательными.

Для PR, включая форки, используется `pull_request` с `contents: read`. Участникам, впервые присылающим изменения из форка, требуется разрешение на запуск. Сначала проверьте изменения workflow и скриптов. CI не использует секреты сервера. Для очереди слияния предусмотрен `merge_group` с событием `checks_requested`. Сама очередь в репозитории не включена.

Только после успешной проверки push в `main` CI передаёт два архива образов заданию `publish` через временный артефакт GitHub Actions со сроком хранения один день. Это задание получает `packages: write` и встроенный `GITHUB_TOKEN`, загружает проверенные образы без пересборки и отправляет их в GHCR. При повторном запуске спустя сутки перезапустите весь workflow, чтобы заново создать артефакт.

### Если GHCR временно недоступен

Для каждого образа [скрипт публикации](../.github/push-image.sh) выполняет до четырёх попыток `docker push` с паузами 10, 20 и 40 секунд. Повторяется только отправка текущего тега. Например, если GHCR вернул `unknown blob` для VPN-образа, основной образ повторно не отправляется. После четвёртой ошибки задание завершается с ошибкой и блокирует CD, даже если один образ уже доступен.

В журнале **Publish tested images to GHCR** проверьте причину ошибки. При сбое реестра после восстановления используйте **Re-run failed jobs**, пока доступен артефакт с образами. При отказе в доступе сначала проверьте права пакета. В PR шаг **Test Docker push retries** моделирует сбои без доступа к GHCR. Локально его можно выполнить командой `bash .github/test-push-image.sh`.

## Что получает CD

Сборка рассчитана на Linux x86-64. Для ARM-сервера сначала добавьте сборку и проверку arm64. В таблице `<sha>` — все 40 символов SHA коммита в `main`.

| Образ в GHCR | Выход задания `publish` | Переменная Compose |
| --- | --- | --- |
| `ghcr.io/ivannikandrov2003-crypto/parser-ecom-app:<sha>` | `app_image` | `APP_IMAGE` |
| `ghcr.io/ivannikandrov2003-crypto/parser-ecom-telegram-vpn:<sha>` | `telegram_vpn_image` | `TELEGRAM_VPN_IMAGE` |

Каждый выход содержит полную ссылку вида `ghcr.io/…@sha256:…`. Передавайте её без изменений. Повторный запуск для того же SHA может обновить тег, а digest однозначно задаёт содержимое. Ссылки также видны в Summary успешного запуска. CI не публикует `latest`.

Основной образ используют `migrate`, `app`, `parser`, `ai`, `telegram`, `email` и `cleanup`. С [VPN-оверлеем](../docker-compose.vpn.yml) только `telegram` переходит на второй образ. Без переменных сохраняются локальные имена образов.

После первого слияния проверьте в [Actions](https://github.com/ivannikandrov2003-crypto/parser-ecom/actions) результат **Publish to GHCR** и обе ссылки в Summary. Если публикация возвращает 403, проверьте доступ репозитория на запись в настройках каждого пакета **Manage Actions access** и политики организации. Проверьте видимость пакетов перед выдачей доступа серверу.

## Как устроен CD

После успешного **Publish to GHCR** CI вызывает [`.github/workflows/deploy.yml`](../.github/workflows/deploy.yml) с `revision`, `app_image` и `telegram_vpn_image`. Отдельного триггера `push` у CD нет. Задание работает в GitHub Environment `production`, в группе `production-deploy`, без отмены уже начатого релиза. Если к старту деплоя `main` уже указывает на другой коммит, запуск пропускается и сервер не меняется.

Workflow читает секреты и переменные только по имени. Значения в git не кладутся.

Секреты Environment `production`:

| Имя | Назначение |
| --- | --- |
| `SSH_HOST` | Хост сервера |
| `SSH_USER` | Пользователь SSH |
| `SSH_PRIVATE_KEY` | Закрытый ключ деплоя, не ключ из git |
| `SSH_KNOWN_HOSTS` | Строки `known_hosts` сервера, сверенные по доверенному каналу |
| `DEPLOY_PATH` | Необязательно. По умолчанию `/home/shib1e/parser-ecom` |
| `GHCR_USERNAME` | Необязательно: пакеты текущего репозитория читаются без логина |
| `GHCR_TOKEN` | Необязательно, PAT с `read:packages` |

Переменные Environment `production`:

| Имя | Назначение |
| --- | --- |
| `DEPLOY_PATH` | Каталог Compose, если не задан одноимённый секрет |
| `COMPOSE_PROJECT_NAME` | По умолчанию `parser-ecom`. Другое имя создаст новые тома |
| `DEPLOY_USE_VPN` | По умолчанию `true`: текущий стек запущен с [docker-compose.vpn.yml](../docker-compose.vpn.yml) |
| `DEPLOY_CONFIRM_LIVE` | По умолчанию `false`. Первый выкат на уже работающий стек без этого флага останавливается |
| `SSH_PORT` | Порт SSH. По умолчанию `22` |

Пока обязательные SSH-секреты пусты, деплой завершается ошибкой и к серверу не подключается. Даже после их добавления первый релиз не пересоздаёт живые контейнеры, пока `DEPLOY_CONFIRM_LIVE` не равен `true`.

### Подготовка сервера

- Установите Docker с Compose v2 или новее, `curl` и откройте SSH для ключа из `SSH_PRIVATE_KEY`. Текущий сервер уже держит стек в `/home/shib1e/parser-ecom` под проектом `parser-ecom`.
- Положите `.env` с правами 600 по [образцу](../.env.example). CD этот файл не создаёт и не перезаписывает.
- Задайте уникальные `NEWS_DB_PASSWORD`, `NEWS_WEB_PASSWORD`, `NEWS_PARSER_PASSWORD`, `NEWS_AI_PASSWORD`, `NEWS_CLEANUP_PASSWORD`. Заполните данные GigaChat, TDLib, Telegram, SMTP и администратора для используемых функций. На стенде отключите публикации через `TELEGRAM_PUBLISH_ENABLED=false` и не задавайте почтовые доступы.
- За HTTPS-прокси на том же хосте задайте `APP_PORT=127.0.0.1:8000`. Текущий Compose использует только `APP_PORT` и игнорирует `APP_BIND_IP`. PostgreSQL и Elasticsearch оставьте во внутренней сети. Для VPN положите профили в `DEPLOY_PATH/vpn/`, нужны `/dev/net/tun` и `NET_ADMIN`.
- Если пакеты GHCR закрыты, сервер должен уметь их читать: либо через секреты `GHCR_USERNAME` и `GHCR_TOKEN`, либо через заранее выполненный `docker login ghcr.io`.
- SQL [`docker/postgres-roles.sql`](../docker/postgres-roles.sql) создаёт роли только на пустом томе. Смена пароля в `.env` уже существующую роль не обновляет.

### Порядок релиза и откат

CD копирует Compose-файлы во временный каталог `releases/incoming`, затем [`deploy-remote.sh`](../.github/deploy-remote.sh) сохраняет текущий релиз в `releases/previous`, подставляет новые файлы и выполняет:

```bash
docker compose pull
docker compose up -d --no-build --wait --wait-timeout 180 postgres elasticsearch
docker compose run --rm --no-deps migrate
docker compose up -d --no-build --no-deps --wait --wait-timeout 180 \
  app parser ai longread-worker telegram email cleanup
curl -fsS -o /dev/null http://127.0.0.1:8000/healthz
```

Адрес проверки берётся из `APP_PORT` в серверном `.env`. После релиза проверьте внешний HTTPS, логи и перезапуски воркеров. Успешные SHA и digest пишутся в `current-release` без секретов приложения.

При ошибке миграции или healthcheck деплой останавливается. Если есть `releases/previous`, скрипт возвращает предыдущие Compose-файлы и digest. Для первого перехода с локальных образов `parser-ecom-app` и `parser-ecom-telegram-vpn` CD сохраняет их как `parser-ecom-rollback-*:previous`. Мигратор применяет SQL только вперёд: при несовместимой схеме нужна исправляющая миграция или восстановление из копии БД. Перед первым боевым релизом сделайте резервную копию данных. Сохраняйте тома `postgres-data`, `elasticsearch-data` и `tdlib-session`. На сервере не выполняйте `down -v`. Первый выкат с текущего `main` обновит код с `a82a1d6` и добавит сервис `longread-worker`.

## Локальная проверка из корня репозитория

```bash
set -e
git fetch origin main
uvx --from ruff==0.17.8 bash .github/quality.sh origin/main
docker compose --env-file /dev/null config -q
docker compose --env-file /dev/null -f docker-compose.yml -f docker-compose.local.yml config -q
docker compose --env-file /dev/null -f docker-compose.yml -f docker-compose.vpn.yml config -q
bash .github/test-deploy.sh
docker build -t parser-ci:app .
docker run --rm --init --shm-size=1g -e RUN_PLAYWRIGHT_TEST=1 \
  -v "$PWD/tests:/opt/parser-ecom/tests:ro" parser-ci:app python -m unittest discover -s tests -v
APP_IMAGE=parser-ci:app bash .github/smoke.sh
docker build -f Dockerfile.telegram-vpn -t parser-ci:telegram-vpn .
docker run --rm parser-ci:telegram-vpn xray version
images=$(mktemp -d)
bash .github/scan.sh "$images"
rm -f "$images/app.tar" "$images/telegram-vpn.tar"
rmdir "$images"
```

Для примера нужны Git, uv, Bash, Docker с Compose и curl. Проверка формата сравнивает коммиты, поэтому незакоммиченные правки можно проверить отдельно через `uvx ruff@0.17.8 format --check путь_к_файлу.py`.

Скрипт проверки HTTP создаёт отдельный проект Compose со случайным портом на loopback и удаляет его временные тома при завершении. Для быстрого прогона с установленными зависимостями используйте `PYTHON_DOTENV_DISABLED=1 python -m unittest discover -s tests -v`. Без `RUN_PLAYWRIGHT_TEST=1` тест Chromium пропускается.
