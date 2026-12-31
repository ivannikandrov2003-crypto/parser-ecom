#!/usr/bin/env bash
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
script="$root/.github/deploy-remote.sh"
workdir=$(mktemp -d)
trap 'rm -rf "$workdir"' EXIT

app_image="ghcr.io/ivannikandrov2003-crypto/parser-ecom-app@sha256:$(printf 'a%.0s' {1..64})"
vpn_image="ghcr.io/ivannikandrov2003-crypto/parser-ecom-telegram-vpn@sha256:$(printf 'b%.0s' {1..64})"
revision=$(printf 'c%.0s' {1..40})

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

expect_fail() {
  local label=$1
  shift
  if "$@" >/dev/null 2>&1; then
    fail "$label should have failed"
  fi
  echo "PASS: $label"
}

mkdir -p "$workdir/docker"
cp "$root/docker-compose.yml" "$root/docker-compose.vpn.yml" "$workdir/"
cp "$root/docker/postgres-roles.sql" "$workdir/docker/postgres-roles.sql"

expect_fail "missing DEPLOY_PATH" \
  env -u DEPLOY_PATH REVISION="$revision" APP_IMAGE="$app_image" TELEGRAM_VPN_IMAGE="$vpn_image" \
  bash "$script"

expect_fail "relative digest rejected" \
  env DEPLOY_PATH="$workdir" REVISION="$revision" APP_IMAGE="parser-ecom-app" TELEGRAM_VPN_IMAGE="$vpn_image" \
  bash "$script"

expect_fail "missing .env" \
  env DEPLOY_PATH="$workdir" REVISION="$revision" APP_IMAGE="$app_image" TELEGRAM_VPN_IMAGE="$vpn_image" \
  DRY_RUN=true bash "$script"

printf 'APP_PORT=127.0.0.1:8000\n' > "$workdir/.env"
chmod 600 "$workdir/.env"

if ! env DEPLOY_PATH="$workdir" REVISION="$revision" APP_IMAGE="$app_image" \
  TELEGRAM_VPN_IMAGE="$vpn_image" DEPLOY_USE_VPN=false DRY_RUN=true bash "$script"; then
  fail "dry run with Compose files and .env"
fi
echo "PASS: dry run"

expect_fail "VPN overlay requires vpn directory" \
  env DEPLOY_PATH="$workdir" REVISION="$revision" APP_IMAGE="$app_image" \
  TELEGRAM_VPN_IMAGE="$vpn_image" DEPLOY_USE_VPN=true DRY_RUN=true bash "$script"

mkdir "$workdir/vpn"
if ! env DEPLOY_PATH="$workdir" REVISION="$revision" APP_IMAGE="$app_image" \
  TELEGRAM_VPN_IMAGE="$vpn_image" DEPLOY_USE_VPN=true DRY_RUN=true bash "$script"; then
  fail "dry run with VPN overlay"
fi
echo "PASS: VPN dry run"
