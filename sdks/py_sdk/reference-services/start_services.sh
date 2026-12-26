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

--local   Start Registry, Router, Scheduler as local Python processes
--docker  Start services via docker compose
--no-wait Do not wait in foreground (local mode only)

Local mode runs the SDK of this checkout with the first Python in PATH. If that
has no grpcio or protobuf, it installs requirements.txt into the active virtual
environment, or into venv in the repository root. It never changes another Python.
EOF
      exit 0
      ;;
  esac
done

if [[ "$MODE" == "docker" ]]; then
  echo "🚀 Starting Python reference services (Docker)"
  # shellcheck disable=SC1091
  source ../scripts/lib.sh
  detect_compose || exit 1
  $COMPOSE_CMD -f docker/docker-compose.yml up --build -d
  echo "✅ Started. Registry: 50052, Router: 50051"
  exit 0
fi

echo "🚀 Starting Python reference services (Local)"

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

# Use the SDK of this checkout, even if another version is installed.
PYTHONPATH="$(cd .. && pwd)${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONPATH

# Succeeds once the server at HOST:PORT ($1) answers
answers() {
  "$PYTHON" -c 'import sys, grpc
grpc.channel_ready_future(grpc.insecure_channel(sys.argv[1])).result(timeout=1)' "$1" 2>/dev/null
}

has_packages() { "$1" -c 'import google.protobuf, google.rpc.status_pb2, grpc' &>/dev/null; }

PYTHON="$(command -v python || command -v python3)" || { echo "Python 3 not found." >&2; exit 1; }
if ! has_packages "$PYTHON"; then
  if [[ -z "${VIRTUAL_ENV:-}" ]]; then
    VIRTUAL_ENV="$(cd ../../.. && pwd)/venv"  # The one that quickstart.sh uses
    if [[ ! -x "$VIRTUAL_ENV/bin/python" ]]; then
      echo "Creating a Python environment in $VIRTUAL_ENV"
      # "python" can be Python 2, and "python3" can be missing.
      "$(command -v python3 || echo "$PYTHON")" -m venv "$VIRTUAL_ENV" || exit 1
    fi
  fi
  PYTHON="$VIRTUAL_ENV/bin/python"
  if ! has_packages "$PYTHON"; then
    echo "Installing the service requirements into $VIRTUAL_ENV"
    "$PYTHON" -m pip install -q -r requirements.txt || { echo "The installation failed." >&2; exit 1; }
  fi
fi
if ! "$PYTHON" -c 'import sw4rm.protos.router_pb2_grpc'; then
  echo "The protobuf code is missing or does not fit. Run 'make protos' in the repository root." >&2
  exit 1
fi

# The ports are in the names, so that two stacks do not share a file.
PIDFILES=(".registry-$REGISTRY_PORT.pid" ".router-$ROUTER_PORT.pid" ".scheduler-$SCHEDULER_PORT.pid")
PIDS=()

stop_all() {
  local pidfile
  for pidfile in "${PIDFILES[@]}"; do stop_from_pidfile "$pidfile" || true; done
}

# start_service NAME PORT PIDFILE: start a service and wait until it answers
start_service() {
  local name="$1" port="$2" pid host="${REFERENCE_BIND_HOST:-127.0.0.1}" _attempt
  case "$host" in 0.0.0.0) host=127.0.0.1 ;; ::|'[::]') host='[::1]' ;; [!\[]*:*) host="[$host]" ;; esac
  "$PYTHON" "hive/${name}_service.py" &
  pid=$!
  PIDS+=("$pid")
  write_pidfile "$pid" "$3"
  for _attempt in {1..60}; do
    kill -0 "$pid" 2>/dev/null || break
    if answers "$host:$port" && kill -0 "$pid" 2>/dev/null; then return 0; fi
    sleep 0.3
  done
  echo "The $name did not start; see its message above." >&2
  stop_all
  exit 1
}

trap 'echo; echo "🛑 Stopping services..."; stop_all; exit 0' INT TERM
start_service registry "$REGISTRY_PORT" "${PIDFILES[0]}"
start_service router "$ROUTER_PORT" "${PIDFILES[1]}"
start_service scheduler "$SCHEDULER_PORT" "${PIDFILES[2]}"

echo "Started. Registry: $REGISTRY_PORT, Router: $ROUTER_PORT, Scheduler: $SCHEDULER_PORT"
echo "Stop with ./stop_services.sh --local, with the same *_PORT settings."

if [[ $NO_WAIT -eq 0 ]]; then
  echo "Press Ctrl+C to stop."
  wait "${PIDS[@]}" || true
fi
