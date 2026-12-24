#!/usr/bin/env bash
set -euo pipefail

DB_CONTAINER="dda-operator-demo-postgres"
DB_PORT="55432"
RUN_DIR="${XDG_RUNTIME_DIR:-/tmp}/dda-operator-demo-${UID}"
APP_PID_FILE="$RUN_DIR/mistral-dev.pid"
LOG_FILE="$RUN_DIR/mistral-dev.jsonl"
BASELINE_FILE="$RUN_DIR/listeners.before"
AFTER_FILE="$RUN_DIR/listeners.after"
APP_PID=""
DB_TOUCHED=0
DB_WAS_RUNNING=0
DOCKER=(docker)

fail() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

need() {
  command -v "$1" >/dev/null 2>&1 || fail "Missing required command: $1"
}

assert_loopback() {
  case "$1" in
    127.0.0.1:*|::1:*|\[::1\]:*) return 0 ;;
    *) return 1 ;;
  esac
}

db_listeners() {
  ss -ltnH | awk -v suffix=":$DB_PORT" \
    'length($4) >= length(suffix) && substr($4, length($4) - length(suffix) + 1) == suffix {print $4}'
}

verify_db_container() {
  "${DOCKER[@]}" inspect "$DB_CONTAINER" | python3 -c '
import json
import sys

data = json.load(sys.stdin)[0]
config = data.get("Config", {})
host = data.get("HostConfig", {})
args = [str(value) for value in (config.get("Entrypoint") or []) + (config.get("Cmd") or [])]
image = config.get("Image", "")
listen = [value.split("=", 1)[1] for value in args if value.startswith("listen_addresses=")]
ports = [value.split("=", 1)[1] for value in args if value.startswith("port=")]
mounts = data.get("Mounts") or []
volume = any(
    mount.get("Name") == "dda-operator-demo-pgdata"
    and mount.get("Destination") == "/var/lib/postgresql/data"
    for mount in mounts
)
valid = (
    image in {"postgres:17", "docker.io/library/postgres:17"}
    and host.get("NetworkMode") == "host"
    and "postgres" in args
    and listen == ["127.0.0.1"]
    and ports == ["55432"]
    and volume
)
sys.exit(0 if valid else 1)
' || fail "Existing Postgres container is not the owned demo configuration"
}

wait_for_db() {
  local ready=0
  for _ in {1..30}; do
    if "${DOCKER[@]}" exec "$DB_CONTAINER" \
      pg_isready -h 127.0.0.1 -p "$DB_PORT" -U postgres >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 2
  done
  [[ "$ready" -eq 1 ]] || fail "Postgres did not become ready"
}

verify_db_listener() {
  local endpoint
  while IFS= read -r endpoint; do
    [[ -z "$endpoint" ]] && continue
    assert_loopback "$endpoint" || fail "Non-loopback Postgres listener: $endpoint"
  done < <(db_listeners)
}

verify_new_listeners() {
  local endpoint
  ss -ltnH | awk '{print $4}' | sort -u > "$AFTER_FILE"
  while IFS= read -r endpoint; do
    [[ -z "$endpoint" ]] && continue
    assert_loopback "$endpoint" || fail "Non-loopback application listener: $endpoint"
  done < <(comm -13 "$BASELINE_FILE" "$AFTER_FILE")
}

print_running() {
  if [[ -f "$LOG_FILE" ]]; then
    grep -oE 'http://(127\.0\.0\.1|localhost):[0-9]+' "$LOG_FILE" | sort -u || true
  fi
  printf 'Demo log: %s\n' "$LOG_FILE"
  printf 'Open the loopback gateway URL from the log on the Spark desktop.\n'
  printf 'Operator identity: synthetic-operator\n'
}

verify_existing_app() {
  local pid="$1"
  [[ "$pid" =~ ^[0-9]+$ ]] || fail "Invalid recorded app PID"
  kill -0 "$pid" >/dev/null 2>&1 || fail "Recorded app process is not running"
  ps -p "$pid" -o args= | grep -q 'mistral dev' || fail "Recorded PID is not mistral dev"
  [[ -f "$LOG_FILE" ]] || fail "Demo log is missing; stop the app before rerunning"
  grep -q 'allReady' "$LOG_FILE" || fail "Recorded app is not ready; see $LOG_FILE"
  [[ -f "$BASELINE_FILE" ]] || fail "Listener baseline is missing; stop the app before rerunning"
  "${DOCKER[@]}" container inspect "$DB_CONTAINER" >/dev/null 2>&1 || \
    fail "Demo Postgres container is missing"
  verify_db_container
  [[ "$("${DOCKER[@]}" inspect -f '{{.State.Running}}' "$DB_CONTAINER")" == "true" ]] || \
    fail "Demo Postgres container is not running"
  wait_for_db
  verify_db_listener
  verify_new_listeners
  print_running
}

cleanup() {
  local status=$?
  if [[ $status -ne 0 ]]; then
    if [[ -n "$APP_PID" ]]; then
      kill -- -"$APP_PID" >/dev/null 2>&1 || true
    fi
    if [[ "$DB_TOUCHED" -eq 1 && "$DB_WAS_RUNNING" -eq 0 ]]; then
      "${DOCKER[@]}" stop "$DB_CONTAINER" >/dev/null 2>&1 || true
    fi
  fi
}

main() {
  local repo_root image arch endpoint pid ready manifest db_exists
  repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  cd "$repo_root"

  need git
  need curl
  need docker
  need ss
  need setsid
  need ps
  need python3
  [[ "$(uname -m)" == "aarch64" || "$(uname -m)" == "arm64" ]] || \
    fail "This installer requires an ARM64 DGX Spark host"

  if ! docker info >/dev/null 2>&1; then
    need sudo
    sudo -n true >/dev/null 2>&1 || \
      fail "Docker requires group membership or cached sudo credentials; run 'sudo -v' first"
    DOCKER=(sudo -n docker)
  fi
  "${DOCKER[@]}" info >/dev/null 2>&1 || fail "Docker server is unavailable"

  if [[ -f "$APP_PID_FILE" ]]; then
    pid="$(cat "$APP_PID_FILE")"
    if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" >/dev/null 2>&1; then
      verify_existing_app "$pid"
      return 0
    fi
    rm -f "$APP_PID_FILE"
  fi

  export PATH="$HOME/.mistral/bin:$HOME/.bun/bin:$HOME/.local/bin:$PATH"
  if ! command -v mistral >/dev/null 2>&1 || ! command -v bun >/dev/null 2>&1; then
    curl -fsSL https://mistral.ai/cli/install.sh | MISTRAL_INSTALL_BUN=1 bash
    export PATH="$HOME/.mistral/bin:$HOME/.bun/bin:$HOME/.local/bin:$PATH"
  fi
  need mistral
  if ! mistral context show >/dev/null 2>&1; then
    fail "Mistral CLI is not authenticated; run 'mistral login' in this terminal first"
  fi
  if ! command -v uv >/dev/null 2>&1; then
    curl --proto '=https' --tlsv1.2 -LsSf \
      https://releases.astral.sh/github/uv/releases/download/0.13.7/uv-installer.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
  fi
  need bun
  need uv

  git merge-base --is-ancestor 49e2296 HEAD || \
    fail "The operator startup fix is missing; update the prototype branch"
  [[ -z "$(git status --porcelain)" ]] || \
    fail "Repository has local changes; preserve or stash them before running"

  mkdir -p "$RUN_DIR"
  chmod 700 "$RUN_DIR"
  trap cleanup EXIT

  bun run install-all
  bunx nx run web:gen-routes

  for image in \
    python:3.14-slim \
    ghcr.io/astral-sh/uv:0.13.7 \
    node:26-slim \
    oven/bun:1.4.4 \
    postgres:17
do
    printf 'Checking ARM64 manifest: %s\n' "$image"
    manifest="$("${DOCKER[@]}" buildx imagetools inspect "$image")"
    grep -q 'Platform:.*linux/arm64' <<< "$manifest" || \
      fail "Missing linux/arm64 manifest: $image"
  done

  "${DOCKER[@]}" buildx build --platform linux/arm64 --load \
    -f deploy/docker/Dockerfile.api --target api \
    -t dda-operator-api:arm64 .
  "${DOCKER[@]}" buildx build --platform linux/arm64 --load \
    -f deploy/docker/Dockerfile.worker --target workflows \
    -t dda-operator-worker:arm64 .
  "${DOCKER[@]}" buildx build --platform linux/arm64 --load \
    -f deploy/docker/Dockerfile.web --target runtime \
    --build-arg VITE_API_URL= \
    -t dda-operator-web:arm64 .

  for image in dda-operator-api:arm64 dda-operator-worker:arm64 dda-operator-web:arm64; do
    arch="$("${DOCKER[@]}" image inspect "$image" --format '{{.Os}}/{{.Architecture}}')"
    [[ "$arch" == "linux/arm64" ]] || fail "Unexpected image architecture for $image: $arch"
  done

  ss -ltnH | awk '{print $4}' | sort -u > "$BASELINE_FILE"

  db_exists=0
  if "${DOCKER[@]}" container inspect "$DB_CONTAINER" >/dev/null 2>&1; then
    db_exists=1
    verify_db_container
    if [[ "$("${DOCKER[@]}" inspect -f '{{.State.Running}}' "$DB_CONTAINER")" == "true" ]]; then
      DB_WAS_RUNNING=1
    fi
  elif [[ -n "$(db_listeners)" ]]; then
    fail "Port $DB_PORT is already in use by an unowned process"
  fi
  if [[ "$DB_WAS_RUNNING" -eq 0 && -n "$(db_listeners)" ]]; then
    fail "Port $DB_PORT is occupied; stop the unowned listener before starting the demo"
  fi

  DB_TOUCHED=1
  if [[ "$db_exists" -eq 1 ]]; then
    if [[ "$DB_WAS_RUNNING" -eq 0 ]]; then
      "${DOCKER[@]}" start "$DB_CONTAINER" >/dev/null
    fi
  else
    "${DOCKER[@]}" run -d --name "$DB_CONTAINER" \
      --network host \
      -e POSTGRES_USER=postgres \
      -e POSTGRES_PASSWORD=postgres \
      -e POSTGRES_DB=postgres \
      -v dda-operator-demo-pgdata:/var/lib/postgresql/data \
      postgres:17 postgres -c listen_addresses=127.0.0.1 -c port="$DB_PORT" >/dev/null
  fi

  wait_for_db
  verify_db_listener

  export DATABASE_URL="postgresql+asyncpg://postgres:postgres@127.0.0.1:$DB_PORT/postgres"
  export OPERATOR_DEMO_ENABLED=true
  export OPERATOR_SESSION_TTL_SECONDS=3600
  export TELEMETRY_ENABLED=false
  export MISTRAL_SDK_TELEMETRY=false
  export MISTRAL_SECRETS_ENABLED=false
  export TEMPORAL_PAYLOAD_ENCRYPTION=null
  export HOST=127.0.0.1
  export VITE_API_URL=

  bunx nx run db:migrate
  bash tools/uv.sh run --no-sync --all-packages python -m dda_call_center.operator.demo

  : > "$LOG_FILE"
  nohup setsid mistral dev --filter web,api --no-open --json \
    > "$LOG_FILE" 2>&1 < /dev/null &
  APP_PID=$!
  printf '%s\n' "$APP_PID" > "$APP_PID_FILE"

  ready=0
  for _ in {1..90}; do
    if ! kill -0 "$APP_PID" >/dev/null 2>&1; then
      tail -80 "$LOG_FILE" >&2 || true
      fail "mistral dev exited before becoming ready"
    fi
    if grep -q 'allReady' "$LOG_FILE"; then
      ready=1
      break
    fi
    sleep 2
  done
  [[ "$ready" -eq 1 ]] || fail "mistral dev did not become ready; see $LOG_FILE"

  verify_new_listeners

  trap - EXIT
  printf 'Demo started successfully.\n'
  print_running
  printf 'Stop app: kill -- -%s\n' "$APP_PID"
  printf 'Stop Postgres: sudo docker stop %s\n' "$DB_CONTAINER"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
