#!/bin/bash
set -e

cd "$(dirname "$0")"

MODE="docker"
NO_WAIT=0
for arg in "$@"; do
  case "$arg" in
    --local) MODE="local" ;;
    --docker) MODE="docker" ;;
    --no-wait|--detach) NO_WAIT=1 ;;
    -h|--help)
      cat <<EOF
Usage: ./start_services.sh [--local|--docker] [--no-wait]
Default: --docker

--local   Start Registry, Router, Scheduler as local Rust binaries
--docker  Start services via docker compose
--no-wait Do not wait in foreground (local mode only)
EOF
      exit 0
      ;;
  esac
done

if [[ "$MODE" == "docker" ]]; then
  echo "Starting Rust reference services (Docker)"
  # shellcheck disable=SC1091
  source ../scripts/lib.sh
  detect_compose || exit 1
  $COMPOSE_CMD -f docker/docker-compose.yml up --build -d
  echo "Started. Registry: 50052, Router: 50051, Scheduler: 50053"
  exit 0
fi

echo "Starting Rust reference services (local)"

export REGISTRY_PORT="${REGISTRY_PORT:-50052}"
export ROUTER_PORT="${ROUTER_PORT:-50051}"
export SCHEDULER_PORT="${SCHEDULER_PORT:-50053}"
HOST="${REFERENCE_BIND_HOST:-127.0.0.1}"

# shellcheck disable=SC1091
source ../scripts/lib.sh

for setting in REGISTRY_PORT ROUTER_PORT SCHEDULER_PORT; do
  if port_is_open "${!setting}" "$HOST"; then
    echo "Port ${!setting} is in use. Set $setting to use another one, or stop its process." >&2
    exit 1
  fi
done

cargo build --bins
BIN="${CARGO_TARGET_DIR:-$PWD/target}/debug"

stop_all() {
  local name
  for name in scheduler router registry; do
    stop_from_pidfile ".$name.pid" "/$name-service$"
  done
}
trap 'echo "Stopping the services"; stop_all; exit 0' INT TERM

# Start service NAME and wait until it listens on PORT.
start() {
  local name="$1" port="$2"
  "$BIN/$name-service" &
  echo $! > ".$name.pid"
  if ! wait_for_service $! "$port" "$HOST"; then
    echo "The $name service did not start on $HOST:$port. See its message above." >&2
    stop_all
    exit 1
  fi
}

start registry "$REGISTRY_PORT"
start router "$ROUTER_PORT"
start scheduler "$SCHEDULER_PORT"

echo "Started on $HOST: Registry $REGISTRY_PORT, Router $ROUTER_PORT, Scheduler $SCHEDULER_PORT"
echo "To stop them, run ./stop_services.sh --local"

[[ $NO_WAIT -eq 1 ]] && exit 0
while true; do
  for name in registry router scheduler; do
    if ! kill -0 "$(cat ".$name.pid" 2>/dev/null)" 2>/dev/null; then
      # The stop script removes the file shortly after the process has ended.
      sleep 1
      if [[ ! -f ".$name.pid" ]]; then
        echo "The services were stopped"
        exit 0
      fi
      echo "The $name service has ended. Stopping the others." >&2
      stop_all
      exit 1
    fi
  done
  sleep 1
done
