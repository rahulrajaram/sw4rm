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

--local   Stop the binaries that ./start_services.sh --local started
--docker  Stop docker-compose stack
EOF
      exit 0
      ;;
  esac
done

if [[ "$MODE" == "docker" ]]; then
  echo "Stopping Rust reference services (Docker)"
  # shellcheck disable=SC1091
  source ../scripts/lib.sh
  detect_compose || exit 1
  $COMPOSE_CMD -f docker/docker-compose.yml down
  echo "Stopped"
  exit 0
fi

echo "Stopping Rust reference services (Local)"

# shellcheck disable=SC1091
source ../scripts/lib.sh
for name in scheduler router registry; do
  stop_from_pidfile ".$name.pid" "/$name-service$"
done

echo "Stopped"
