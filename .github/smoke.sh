#!/usr/bin/env bash
set -euo pipefail

# Keep the developer's Compose project, .env and volumes out of this check.
export APP_IMAGE="${APP_IMAGE:?Set APP_IMAGE to the local image under test}"
export APP_PORT=127.0.0.1:0
compose() {
  docker compose --env-file /dev/null -f docker-compose.yml -p "parser-ci-$$" "$@"
}
cleanup() {
  if [[ $? != 0 ]]; then
    compose logs --no-color postgres migrate app || true
  fi
  compose down -v
}
trap cleanup EXIT

compose up -d --no-build --wait --wait-timeout 120 app
address=$(compose port app 8000)
test "$(curl -fsS -o /dev/null -w '%{http_code}' "http://$address/healthz")" = 204
test "$(curl -fsS -o /dev/null -w '%{http_code}' "http://$address/")" = 200
