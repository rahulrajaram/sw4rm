#!/bin/bash
set -e

cd "$(dirname "$0")"

MODE="docker"
for arg in "$@"; do
  case "$arg" in
    --local) MODE="local" ;;
    --docker) MODE="docker" ;;
    -h|--help)
      cat <<EOF
Usage: ./stop_services.sh [--local|--docker]
Default: --docker

--local   Stop the processes that start_services.sh --local started from this
          directory with the same REGISTRY_PORT, ROUTER_PORT and SCHEDULER_PORT
--docker  Stop docker-compose stack
EOF
      exit 0
      ;;
  esac
done

if [[ "$MODE" == "docker" ]]; then
  echo "🛑 Stopping Python reference services (Docker)"
  # shellcheck disable=SC1091
  source ../scripts/lib.sh
  detect_compose || exit 1
  $COMPOSE_CMD -f docker/docker-compose.yml down
  echo "✅ Stopped"
  exit 0
fi

echo "🛑 Stopping Python reference services (Local)"

# shellcheck disable=SC1091
source ../scripts/lib.sh
stopped=0
for pidfile in ".scheduler-${SCHEDULER_PORT:-50053}.pid" ".router-${ROUTER_PORT:-50051}.pid" \
    ".registry-${REGISTRY_PORT:-50052}.pid"; do
  if stop_from_pidfile "$pidfile"; then stopped=$((stopped + 1)); fi
done
if [[ $stopped -eq 0 ]]; then
  echo "Nothing to stop: start_services.sh recorded no running service for these ports."
else
  echo "Stopped $stopped services"
fi
