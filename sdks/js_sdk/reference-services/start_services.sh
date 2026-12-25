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

--local   Start Registry, Router, Scheduler as local Node processes
--docker  Start services via docker compose
--no-wait Do not wait in foreground (local mode only)

Local mode reads REGISTRY_PORT, ROUTER_PORT, SCHEDULER_PORT and
REFERENCE_BIND_HOST (default 127.0.0.1).
EOF
      exit 0
      ;;
  esac
done

if [[ "$MODE" == "docker" ]]; then
  echo "Starting JS reference services (Docker)"
  # shellcheck disable=SC1091
  source ../scripts/lib.sh
  detect_compose || exit 1
  $COMPOSE_CMD -f docker/docker-compose.yml up --build -d
  echo "Started. Registry: 50052, Router: 50051, Scheduler: 50053"
  exit 0
fi

echo "Starting JS reference services (Local Node)"

REGISTRY_PORT="${REGISTRY_PORT:-50052}"
ROUTER_PORT="${ROUTER_PORT:-50051}"
SCHEDULER_PORT="${SCHEDULER_PORT:-50053}"
export REGISTRY_PORT ROUTER_PORT SCHEDULER_PORT

# shellcheck disable=SC1091
source ../scripts/lib.sh

for name in REGISTRY_PORT ROUTER_PORT SCHEDULER_PORT; do
  if ! check_port_free "${!name}"; then
    echo "Port ${!name} is busy. Stop the process that uses it, or set $name to another port." >&2
    exit 1
  fi
done

if [ ! -d node_modules ]; then
  npm ci
fi

# The ports are in the names, so that two stacks do not share a file.
PIDFILES=(".registry-$REGISTRY_PORT.pid" ".router-$ROUTER_PORT.pid" ".scheduler-$SCHEDULER_PORT.pid")
PIDS=()

stop_all() {
  local pidfile
  for pidfile in "${PIDFILES[@]}"; do stop_from_pidfile "$pidfile" || true; done
}

# start_service NAME SOURCE PORT PIDFILE: start a service and wait until it listens
start_service() {
  local name="$1" port="$3" pid host="${REFERENCE_BIND_HOST:-127.0.0.1}" _attempt
  host="${host#[}"
  host="${host%]}" # Bash wants an IPv6 address without brackets.
  case "$host" in 0.0.0.0) host=127.0.0.1 ;; ::) host=::1 ;; esac
  # Again, because a service started just now may have the same port.
  if ! check_port_free "$port"; then
    echo "The $name cannot start: port $port is busy." >&2
    stop_all
    exit 1
  fi
  # Not through npx: a signal to npx does not reach the service.
  node --import tsx "$2" &
  pid=$!
  PIDS+=("$pid")
  write_pidfile "$pid" "$4"
  for _attempt in {1..300}; do
    kill -0 "$pid" 2>/dev/null || break
    if (exec 3<>"/dev/tcp/$host/$port") 2>/dev/null; then return 0; fi
    sleep 0.2
  done
  echo "The $name did not start; see its message above." >&2
  stop_all
  exit 1
}

trap 'echo; echo "Stopping services..."; stop_all; exit 0' INT TERM
start_service registry src/registry-service-proper.ts "$REGISTRY_PORT" "${PIDFILES[0]}"
start_service router src/router-service-proper.ts "$ROUTER_PORT" "${PIDFILES[1]}"
start_service scheduler src/scheduler-service.ts "$SCHEDULER_PORT" "${PIDFILES[2]}"

echo "Started. Registry: $REGISTRY_PORT, Router: $ROUTER_PORT, Scheduler: $SCHEDULER_PORT"
echo "Agents: npx tsx agents/backend_agent.ts | npx tsx agents/frontend_agent.ts"
echo "Stop with ./stop_services.sh --local, with the same *_PORT settings."

if [[ $NO_WAIT -eq 0 ]]; then
  echo "Press Ctrl+C to stop."
  wait "${PIDS[@]}" || true
fi
