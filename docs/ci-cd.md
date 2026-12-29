# CI и подключение CD

**Готово:** [workflow CI](../.github/workflows/ci.yml), [проверка запуска](../.github/smoke.sh) и выбор готовых образов через Compose. **Остаётся разработчику CD:** подключить сервер, настроить секреты, запуск деплоя, проверку результата и откат. CI не обращается к серверу.

## Когда запускать деплой

| Событие | Проверки | Публикация в GHCR | Деплой после подключения CD |
| --- | --- | --- | --- |
| PR в `main` | Да | Нет | Нет |
| Группа слияния в очереди GitHub | Да | Нет | Нет |
| Push в `main`, включая merge | Да | После всех проверок | После публикации обоих образов |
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

Для `main` включены обязательный PR, актуальность ветки и обязательная проверка **Build and test** от GitHub Actions. Правило действует и для администраторов. Обязательных одобрений ревьюеров нет. Если меняете `jobs.verify.name`, синхронно обновите имя required check в настройках защиты ветки. Задание **Publish to GHCR** на PR пропускается, его не нужно делать обязательным.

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

## Как подключить CD

Создайте `.github/workflows/deploy.yml` с триггером `workflow_call` и тремя обязательными строковыми входами `revision`, `app_image`, `telegram_vpn_image`. После создания файла добавьте под `jobs` в CI на одном уровне с `verify` следующий блок.

```yaml
  deploy:
    needs: publish
    if: github.event_name == 'push' && github.ref == 'refs/heads/main'
    permissions:
      contents: read
      packages: read
    uses: ./.github/workflows/deploy.yml
    with:
      revision: ${{ github.sha }}
      app_image: ${{ needs.publish.outputs.app_image }}
      telegram_vpn_image: ${{ needs.publish.outputs.telegram_vpn_image }}
```

Зависимость `needs` блокирует запуск при ошибке CI. Не добавляйте отдельный триггер `push` в CD. Внутри вызываемого workflow задайте для задания `environment: production` и общую группу `concurrency` с `cancel-in-progress: false`. Перед изменениями на сервере сравните `revision` с текущей вершиной `main`, чтобы запоздавший запуск не откатил новый релиз.

### Подготовка сервера

- Установите Docker с Compose v2 или новее. Выберите постоянные каталог и имя проекта Compose. При переносе существующей установки сохраните имя проекта, иначе Compose создаст новые тома.
- Для SSH заведите в GitHub Environment `production` секреты `SSH_HOST`, `SSH_USER`, `SSH_PRIVATE_KEY`, `SSH_KNOWN_HOSTS`. Сверьте ключ хоста по доверенному каналу. Для приватного GHCR дайте серверу доступ на чтение обоих пакетов, например через отдельную учётную запись с PAT classic с `read:packages` и `docker login ghcr.io --password-stdin`.
- Доставляйте из `revision` как минимум [docker-compose.yml](../docker-compose.yml), [SQL для создания ролей](../docker/postgres-roles.sql) в каталоге `docker/` и при необходимости VPN-оверлей. SQL инициализирует роли только на пустом томе. Изменение пароля в файле окружения не обновляет существующую роль.
- Храните на сервере `.env` с правами 600 по [образцу](../.env.example). Задайте уникальные `NEWS_DB_PASSWORD`, `NEWS_WEB_PASSWORD`, `NEWS_PARSER_PASSWORD`, `NEWS_AI_PASSWORD`, `NEWS_CLEANUP_PASSWORD`. Заполните данные GigaChat, TDLib, Telegram, SMTP и администратора для используемых функций. На стенде отключите публикации через `TELEGRAM_PUBLISH_ENABLED=false` и не задавайте почтовые доступы.
- За HTTPS-прокси на том же хосте задайте `APP_PORT=127.0.0.1:8000`. Текущий Compose использует только `APP_PORT` и игнорирует `APP_BIND_IP`. PostgreSQL и Elasticsearch оставьте во внутренней сети. Для VPN нужны каталог `vpn/` с профилями, устройство `/dev/net/tun` и `NET_ADMIN`.

### Порядок релиза и откат

Сохраните предыдущие digest и версию Compose, сделайте резервную копию БД. Для несовместимых миграций заранее остановите старые воркеры и переведите сайт в режим обслуживания. Пример команд на сервере для Bash, где CD уже экспортировал ссылки на образы из входов.

```bash
set -euo pipefail
: "${APP_IMAGE:?missing app digest}"
dc=(docker compose -f docker-compose.yml)
# При использовании VPN раскомментируйте обе строки
# : "${TELEGRAM_VPN_IMAGE:?missing VPN digest}"
# dc+=(-f docker-compose.vpn.yml)
"${dc[@]}" config -q
"${dc[@]}" pull
"${dc[@]}" up -d --no-build --wait --wait-timeout 180 postgres elasticsearch
"${dc[@]}" run --rm --no-deps migrate
"${dc[@]}" up -d --no-build --no-deps --wait --wait-timeout 120 app parser ai telegram email cleanup
"${dc[@]}" ps -a
curl -fsS -o /dev/null http://127.0.0.1:8000/healthz
```

Измените адрес проверки при другом порте. После релиза проверьте внешний HTTPS, логи и перезапуски воркеров. Уведомляйте команду об ошибках и сохраняйте SHA и digest успешного релиза. При ошибке миграции остановите деплой. При сбое новой версии верните предыдущие ссылки и Compose, если схема совместима. Мигратор применяет SQL только вперёд. Для несовместимой схемы подготовьте исправляющую миграцию или согласованное восстановление из копии. Сохраняйте тома `postgres-data`, `elasticsearch-data` и `tdlib-session`. На сервере не выполняйте `down -v`.

## Локальная проверка из корня репозитория

```bash
set -e
git fetch origin main
uvx --from ruff==0.17.8 bash .github/quality.sh origin/main
docker compose --env-file /dev/null config -q
docker compose --env-file /dev/null -f docker-compose.yml -f docker-compose.local.yml config -q
docker compose --env-file /dev/null -f docker-compose.yml -f docker-compose.vpn.yml config -q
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
