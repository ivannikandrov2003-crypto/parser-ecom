#!/usr/bin/env bash
# Release the Compose stack in DEPLOY_PATH from already published GHCR digests.
# Does not create .env, does not print secrets, and never runs docker compose down -v.
set -euo pipefail

die() {
  echo "deploy-remote: $*" >&2
  exit 1
}

require_digest() {
  local name=$1 value=$2
  [[ "$value" =~ ^ghcr\.io/[a-z0-9._/-]+@sha256:[a-f0-9]{64}$ ]] ||
    die "$name must be a ghcr.io digest reference"
}

require_image_ref() {
  local name=$1 value=$2
  if [[ "$value" =~ ^ghcr\.io/[a-z0-9._/-]+@sha256:[a-f0-9]{64}$ ]]; then
    return 0
  fi
  [[ "$value" =~ ^parser-ecom-rollback-(app|telegram-vpn):previous$ ]] ||
    die "$name must be a ghcr.io digest or a local rollback tag"
}

read_env_value() {
  local key=$1 file=$2 line value
  line=$(grep -E "^${key}=" "$file" | tail -n 1 || true)
  value=${line#*=}
  value=${value%$'\r'}
  if [[ "$value" == \"*\" && "$value" == *\" ]]; then
    value=${value:1:-1}
  elif [[ "$value" == \'*\' && "$value" == *\' ]]; then
    value=${value:1:-1}
  fi
  printf '%s' "$value"
}

health_url() {
  local app_port host port
  app_port=$(read_env_value APP_PORT "$DEPLOY_PATH/.env")
  app_port=${app_port:-8000}
  if [[ "$app_port" == *:* ]]; then
    host=${app_port%%:*}
    port=${app_port##*:}
    if [[ "$host" == "0.0.0.0" || "$host" == "*" || "$host" == "[::]" ]]; then
      host=127.0.0.1
    fi
    printf 'http://%s:%s/healthz' "$host" "$port"
  else
    printf 'http://127.0.0.1:%s/healthz' "$app_port"
  fi
}

compose() {
  local args=(-f docker-compose.yml)
  if [[ "${DEPLOY_USE_VPN}" == "true" ]]; then
    args+=(-f docker-compose.vpn.yml)
  fi
  docker compose -p "$COMPOSE_PROJECT_NAME" "${args[@]}" "$@"
}

live_stack_running() {
  local ids
  ids=$(docker compose -p "$COMPOSE_PROJECT_NAME" ps -q 2>/dev/null || true)
  [[ -n "$ids" ]]
}

snapshot_local_images() {
  if docker image inspect parser-ecom-app:latest >/dev/null 2>&1; then
    docker tag parser-ecom-app:latest parser-ecom-rollback-app:previous
  fi
  if docker image inspect parser-ecom-telegram-vpn:latest >/dev/null 2>&1; then
    docker tag parser-ecom-telegram-vpn:latest parser-ecom-rollback-telegram-vpn:previous
  fi
  if [[ -f docker-compose.yml ]]; then
    mkdir -p releases/previous/docker
    cp -a docker-compose.yml releases/previous/docker-compose.yml
    if [[ -f docker-compose.vpn.yml ]]; then
      cp -a docker-compose.vpn.yml releases/previous/docker-compose.vpn.yml
    fi
    if [[ -f docker/postgres-roles.sql ]]; then
      cp -a docker/postgres-roles.sql releases/previous/docker/postgres-roles.sql
    fi
    umask 077
    cat > releases/previous/current-release <<EOF
REVISION=local-before-cd
APP_IMAGE=parser-ecom-rollback-app:previous
TELEGRAM_VPN_IMAGE=parser-ecom-rollback-telegram-vpn:previous
DEPLOY_USE_VPN=${DEPLOY_USE_VPN}
EOF
  fi
}

save_release() {
  local dest=$1
  mkdir -p "$dest/docker"
  cp -a docker-compose.yml "$dest/docker-compose.yml"
  if [[ -f docker-compose.vpn.yml ]]; then
    cp -a docker-compose.vpn.yml "$dest/docker-compose.vpn.yml"
  fi
  if [[ -f docker/postgres-roles.sql ]]; then
    cp -a docker/postgres-roles.sql "$dest/docker/postgres-roles.sql"
  fi
  if [[ -f current-release ]]; then
    cp -a current-release "$dest/current-release"
  fi
}

install_incoming() {
  local incoming=$DEPLOY_PATH/releases/incoming
  [[ -f "$incoming/docker-compose.yml" ]] || return 0
  cp -a "$incoming/docker-compose.yml" docker-compose.yml
  if [[ -f "$incoming/docker-compose.vpn.yml" ]]; then
    cp -a "$incoming/docker-compose.vpn.yml" docker-compose.vpn.yml
  fi
  if [[ -f "$incoming/docker/postgres-roles.sql" ]]; then
    mkdir -p docker
    cp -a "$incoming/docker/postgres-roles.sql" docker/postgres-roles.sql
  fi
}

write_current_release() {
  umask 077
  cat > current-release <<EOF
REVISION=${REVISION}
APP_IMAGE=${APP_IMAGE}
TELEGRAM_VPN_IMAGE=${TELEGRAM_VPN_IMAGE}
DEPLOY_USE_VPN=${DEPLOY_USE_VPN}
EOF
}

load_ghcr_token() {
  if [[ -f .ghcr-token ]]; then
    GHCR_TOKEN=$(cat .ghcr-token)
    rm -f .ghcr-token
  fi
}

apply_release() {
  export APP_IMAGE TELEGRAM_VPN_IMAGE
  require_image_ref APP_IMAGE "$APP_IMAGE"
  require_image_ref TELEGRAM_VPN_IMAGE "$TELEGRAM_VPN_IMAGE"
  compose config -q
  if [[ -n "${GHCR_USERNAME:-}" && -n "${GHCR_TOKEN:-}" ]]; then
    printf '%s' "$GHCR_TOKEN" | docker login ghcr.io -u "$GHCR_USERNAME" --password-stdin
  fi
  if [[ "$APP_IMAGE" == ghcr.io/* ]]; then
    compose pull
  fi
  compose up -d --no-build --wait --wait-timeout 180 postgres elasticsearch
  compose run --rm --no-deps migrate
  compose up -d --no-build --no-deps --wait --wait-timeout 180 \
    app parser ai longread-worker telegram email cleanup
  compose ps -a
  curl -fsS -o /dev/null --retry 10 --retry-delay 3 --retry-all-errors "$(health_url)"
}

rollback_previous() {
  local previous=$DEPLOY_PATH/releases/previous
  [[ -f "$previous/docker-compose.yml" ]] || return 1
  [[ -f "$previous/current-release" ]] || return 1
  echo "deploy-remote: rolling back to previous release" >&2
  cp -a "$previous/docker-compose.yml" docker-compose.yml
  if [[ -f "$previous/docker-compose.vpn.yml" ]]; then
    cp -a "$previous/docker-compose.vpn.yml" docker-compose.vpn.yml
  fi
  if [[ -f "$previous/docker/postgres-roles.sql" ]]; then
    mkdir -p docker
    cp -a "$previous/docker/postgres-roles.sql" docker/postgres-roles.sql
  fi
  # Restore the last successful image references. Schema changes stay forward-only.
  set -a
  # shellcheck disable=SC1091
  source "$previous/current-release"
  set +a
  apply_release
  cp -a "$previous/current-release" current-release
}

: "${DEPLOY_PATH:?Set DEPLOY_PATH to the server directory chosen during setup}"
: "${REVISION:?Set REVISION to the 40-character commit SHA}"
: "${APP_IMAGE:?Set APP_IMAGE to the published app digest}"
: "${TELEGRAM_VPN_IMAGE:?Set TELEGRAM_VPN_IMAGE to the published VPN digest}"
COMPOSE_PROJECT_NAME=${COMPOSE_PROJECT_NAME:-parser-ecom}
DEPLOY_USE_VPN=${DEPLOY_USE_VPN:-true}
DEPLOY_CONFIRM_LIVE=${DEPLOY_CONFIRM_LIVE:-false}
DRY_RUN=${DRY_RUN:-false}

[[ "$REVISION" =~ ^[a-f0-9]{40}$ ]] || die "REVISION must be a 40-character SHA"
[[ "$DEPLOY_USE_VPN" == "true" || "$DEPLOY_USE_VPN" == "false" ]] ||
  die "DEPLOY_USE_VPN must be true or false"
[[ "$DEPLOY_CONFIRM_LIVE" == "true" || "$DEPLOY_CONFIRM_LIVE" == "false" ]] ||
  die "DEPLOY_CONFIRM_LIVE must be true or false"
[[ "$COMPOSE_PROJECT_NAME" =~ ^[a-z0-9][a-z0-9_-]*$ ]] ||
  die "COMPOSE_PROJECT_NAME is invalid"
require_digest APP_IMAGE "$APP_IMAGE"
require_digest TELEGRAM_VPN_IMAGE "$TELEGRAM_VPN_IMAGE"

[[ -d "$DEPLOY_PATH" ]] || die "DEPLOY_PATH does not exist: create it on the server first"
cd "$DEPLOY_PATH"
trap 'rm -f "$DEPLOY_PATH/.ghcr-token"' EXIT
load_ghcr_token

if [[ "$DRY_RUN" == "true" && -f releases/incoming/docker-compose.yml ]]; then
  compose_root=$DEPLOY_PATH/releases/incoming
else
  compose_root=$DEPLOY_PATH
fi

[[ -f .env ]] || die ".env is missing in DEPLOY_PATH; copy it from .env.example and fill secrets on the server"
[[ -f "$compose_root/docker-compose.yml" ]] || die "docker-compose.yml is missing"
[[ -f "$compose_root/docker/postgres-roles.sql" ]] || die "docker/postgres-roles.sql is missing"
if [[ "$DEPLOY_USE_VPN" == "true" ]]; then
  [[ -f "$compose_root/docker-compose.vpn.yml" ]] || die "docker-compose.vpn.yml is required when DEPLOY_USE_VPN=true"
  [[ -d vpn ]] || die "vpn/ is required when DEPLOY_USE_VPN=true"
fi

if [[ "$DRY_RUN" == "true" ]]; then
  export APP_IMAGE TELEGRAM_VPN_IMAGE
  (
    cd "$compose_root"
    compose config -q
  )
  echo "deploy-remote: dry run ok for $REVISION"
  exit 0
fi

command -v docker >/dev/null || die "docker is not installed"
docker compose version >/dev/null || die "Docker Compose v2 is required"
command -v curl >/dev/null || die "curl is not installed"

if live_stack_running && [[ ! -f current-release && "$DEPLOY_CONFIRM_LIVE" != "true" ]]; then
  die "live Compose project $COMPOSE_PROJECT_NAME is running; set DEPLOY_CONFIRM_LIVE=true after a backup"
fi

mkdir -p releases
if [[ -f current-release && -f docker-compose.yml ]]; then
  rm -rf releases/previous
  save_release releases/previous
elif live_stack_running; then
  snapshot_local_images
fi
install_incoming

if apply_release; then
  write_current_release
  echo "deploy-remote: deployed $REVISION"
  exit 0
fi

echo "deploy-remote: release $REVISION failed" >&2
if rollback_previous; then
  die "release failed; previous Compose files and images were restored if the schema is compatible"
fi
die "release failed and no previous release was available for rollback"
