#!/bin/bash
# SW4RM Quickstart: start the reference services and send a message between two agents.
#
# Usage: see ./quickstart.sh --help
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"
SERVICES=sdks/py_sdk/reference-services

usage() {
  cat <<EOF
Usage: ./quickstart.sh [--local | --stop | --reset]
  (default)  Start the services with Docker Compose and run the demo
  --local    Start the services as local Python processes and run the demo
  --stop     Stop the services. Stored data is kept
  --reset    Stop the Docker services and delete their stored data
EOF
}

fail() {
  echo "Error: $*" >&2
  exit 1
}

# Compose requires the gateway key for every command, but down does not use it.
compose_down() {
  A2A_API_KEY="${A2A_API_KEY:-unused}" docker compose down "$@"
}

stop() {
  local pidfiles=("$SERVICES"/.*.pid)
  if [[ -e "${pidfiles[0]}" ]]; then
    # The file names have the ports, which can differ from those set now.
    local pidfile name
    for pidfile in "${pidfiles[@]}"; do
      name="$(basename "$pidfile" .pid)"
      [[ -e "$pidfile" && "$name" =~ ^\.(registry|router|scheduler)-([0-9]+)$ ]] || continue
      env "$(tr '[:lower:]' '[:upper:]' <<<"${BASH_REMATCH[1]}")_PORT=${BASH_REMATCH[2]}" \
        bash "$SERVICES/stop_services.sh" --local || fail "could not stop the local services."
    done
  elif ! command -v docker &>/dev/null; then
    fail "docker not found, and no local services were started from here."
  fi
  if command -v docker &>/dev/null; then
    compose_down || fail "could not stop the Docker services."
  fi
  echo "Done. Stored data is kept; ./quickstart.sh --reset deletes the data of the Docker services."
}

reset() {
  command -v docker &>/dev/null || fail "docker not found."
  echo "This deletes the Docker volumes registry-data, router-data and scheduler-data of this"
  echo "stack, with all registered agents, undelivered messages and tasks in them."
  compose_down -v || fail "could not delete the services and their data."
  echo "Done."
}

# Runs with any Python that has the SDK: a local one or the one in the gateway image.
demo() {
  cat <<'DEMO_SCRIPT'
"""Two agents register, and one sends the other a message."""
import json
import os
import queue
import sys
import threading
import time

import grpc

from sw4rm import constants as C
from sw4rm.clients.registry import RegistryClient
from sw4rm.clients.router import RouterClient
from sw4rm.envelope import build_envelope, new_uuid

TIME_LIMIT_S = 30


def connect(name, address):
    channel = grpc.insecure_channel(address)
    try:
        grpc.channel_ready_future(channel).result(timeout=TIME_LIMIT_S)
    except grpc.FutureTimeoutError:
        sys.exit(f"Error: the {name} at {address} did not answer within {TIME_LIMIT_S} s.")
    return channel


def check(ok, problem):
    if not ok:
        sys.exit(f"Error: {problem}")


def main():
    registry = RegistryClient(connect("Registry", os.environ.get("REGISTRY_ADDR") or "localhost:50052"))
    router = RouterClient(connect("Router", os.environ.get("ROUTER_ADDR") or "localhost:50051"))

    print("--- Registering two agents ---")
    for agent_id, capability in (("demo-writer", "code-generation"), ("demo-reviewer", "code-review")):
        answer = registry.register({"agent_id": agent_id, "name": agent_id, "capabilities": [capability]})
        check(answer.accepted, f"{agent_id} was not registered: {answer.reason}")
        print(f"  Registered: {agent_id}")

    print("--- Sending a message: demo-writer -> demo-reviewer ---")
    stream = router.stream_incoming("demo-reviewer")
    request_id, received = new_uuid(), queue.Queue()

    def receive():
        try:
            for item in stream:
                router.ack_delivery("demo-reviewer", item.seq, item.msg.message_id)
                if item.msg.correlation_id == request_id:
                    received.put(item.msg)
        except grpc.RpcError as error:
            received.put(error)

    threading.Thread(target=receive, daemon=True).start()
    # The payload names the recipient: the router sends a message to every other agent.
    payload = json.dumps({"to": "demo-reviewer", "text": "Please review parse_config()."}).encode()
    message, retries, end = None, 0, time.monotonic() + TIME_LIMIT_S
    while message is None:
        # The router knows the reviewer once its stream is open, so an early message can miss it.
        answer = router.send_message(build_envelope(
            producer_id="demo-writer", message_type=C.DATA, payload=payload,
            correlation_id=request_id, idempotency_token=request_id, retry_count=retries))
        try:
            message = received.get(timeout=1)
        except queue.Empty:
            retries += 1
            check(time.monotonic() < end,
                  f"the message did not arrive within {TIME_LIMIT_S} s. Router: {answer.reason}")
    if isinstance(message, grpc.RpcError):
        raise message
    print(f"  demo-reviewer received: {json.loads(message.payload)['text']}")
    stream.cancel()

    print("--- Heartbeats and clean-up ---")
    for agent_id in ("demo-writer", "demo-reviewer"):
        check(registry.heartbeat(agent_id, C.RUNNING).ok, f"the heartbeat of {agent_id} was refused.")
        check(registry.deregister(agent_id, "demo finished").ok, f"{agent_id} was not deregistered.")
        print(f"  {agent_id}: heartbeat OK, deregistered")


try:
    main()
except grpc.RpcError as error:
    sys.exit(f"Error: a call failed with {error.code().name}: {error.details()}")
DEMO_SCRIPT
}

start_docker() {
  command -v docker &>/dev/null || fail "docker not found. Install Docker or use --local."

  # The A2A gateway needs a bearer token. A key in the environment or .env wins.
  local generated=""
  if [[ -z "${A2A_API_KEY:-}" ]] && ! grep -Eqs '^[[:space:]]*(export[[:space:]]+)?A2A_API_KEY=.' .env; then
    generated="$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')"
    export A2A_API_KEY="$generated"
  fi

  echo "[1/2] Starting the services with Docker and waiting until they are healthy..."
  if ! docker compose up --build -d --wait --wait-timeout 180; then
    docker compose ps --all || true
    fail "the services did not become healthy. See: docker compose logs"
  fi

  if [[ -n "$generated" ]]; then
    echo ""
    echo "  Generated a key for the A2A gateway (http://localhost:8080). It is not saved."
    echo "  To call the gateway or run docker compose yourself, first run:"
    echo "    export A2A_API_KEY=$generated"
    echo "  and send this header with POST requests:"
    echo "    Authorization: Bearer \$A2A_API_KEY"
    echo ""
  fi
}

# Puts a Python environment first in PATH. Never changes the system's Python.
use_venv() {
  if [[ -z "${VIRTUAL_ENV:-}" ]]; then
    export VIRTUAL_ENV="$ROOT/venv"
    if [[ ! -x "$VIRTUAL_ENV/bin/python" ]]; then
      echo "  Creating a Python environment in $VIRTUAL_ENV"
      python3 -m venv "$VIRTUAL_ENV" || fail "could not create it. It needs Python 3 with venv."
    fi
  elif [[ ! -x "$VIRTUAL_ENV/bin/python" ]]; then
    fail "VIRTUAL_ENV is $VIRTUAL_ENV, which has no bin/python. Unset it or activate another environment."
  fi
  export PATH="$VIRTUAL_ENV/bin:$PATH"
  # Use the SDK of this checkout, even if another version is installed.
  export PYTHONPATH="$ROOT/sdks/py_sdk${PYTHONPATH:+:$PYTHONPATH}"
  if ! python -c "import grpc_tools, sw4rm" &>/dev/null; then
    echo "  Installing the SDK from this checkout into $VIRTUAL_ENV"
    python -m pip install -q -e ".[dev]" || fail "could not install the SDK."
  fi
  if ! python -c "import sw4rm.protos.router_pb2_grpc" &>/dev/null; then
    python scripts/smoke_protos.py || fail "could not generate the protobuf code."
  fi
}

[[ $# -le 1 ]] || { usage >&2; exit 2; }
case "${1:-}" in
  "") MODE=docker ;;
  --local) MODE=local ;;
  --stop) stop; exit ;;
  --reset) reset; exit ;;
  -h|--help) usage; exit ;;
  *) usage >&2; exit 2 ;;
esac

echo "============================================"
echo "  SW4RM Quickstart"
echo "============================================"

case "$MODE" in
  docker)
    start_docker
    unset REGISTRY_PORT ROUTER_PORT SCHEDULER_PORT  # Compose does not use them.
    echo "[2/2] Running the demo in the gateway's container..."
    demo | docker compose exec -T a2a-gateway python - || fail "the demo failed."
    ;;
  local)
    echo "[1/2] Starting the services as local Python processes..."
    use_venv
    bash "$SERVICES/start_services.sh" --local --no-wait || fail "the services did not start."
    echo "[2/2] Running the demo..."
    demo | REGISTRY_ADDR="localhost:${REGISTRY_PORT:-50052}" ROUTER_ADDR="localhost:${ROUTER_PORT:-50051}" \
      python - || fail "the demo failed. The services may still run; stop them with ./quickstart.sh --stop"
    ;;
esac

echo ""
echo "SW4RM Quickstart complete."
echo ""
echo "  Registry:  localhost:${REGISTRY_PORT:-50052}"
echo "  Router:    localhost:${ROUTER_PORT:-50051}"
echo "  Scheduler: localhost:${SCHEDULER_PORT:-50053}"
[[ "$MODE" == docker ]] && echo "  Gateway:   http://localhost:8080"
echo ""
echo "  Next: documentation/quickstart/first-agent.md"
echo "  Stop: ./quickstart.sh --stop"
