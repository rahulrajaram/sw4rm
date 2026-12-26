# 4.3 Deployment Patterns

This guide runs the reference services locally, in containers, on one server and in Kubernetes. It lists only settings that the services or the Python SDK read.

**The reference services are for development and trusted networks.** They run as single processes, use no TLS, and do not check who an agent is. The Python ones have an optional JWT check and keep their state in SQLite files, except for handoffs and workflows, which are lost on restart. The JavaScript and Rust ones keep it in memory and have no such check. See [implementation coverage](../protocol/implementation.md) and the [security policy](https://github.com/rahulrajaram/sw4rm/blob/master/SECURITY.md).

Important defaults used by the Python SDK (see `sdks/py_sdk/sw4rm/constants.py`):

- Router address env var: `SW4RM_ROUTER_ADDR` (default `localhost:50051`)
- Registry address env var: `SW4RM_REGISTRY_ADDR` (default `localhost:50052`)
- Python accepts these with or without `http://`; its configuration removes the prefix. So do the Rust clients.
- Optional: `AGENT_ID`, `AGENT_NAME` for client identity; sensible defaults apply.

Tip: After setup, validate SDK wiring:

```bash
sw4rm-doctor
```

## 4.3.1 Prerequisites

Choose your OS to prepare a baseline environment for local development and operator workflows.

**macOS (Apple Silicon or Intel)**:


1. Install Homebrew if needed:
    ```bash
    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
    ```
2. Install core tools and Docker Desktop:
    ```bash
    brew install python@3.11 kubectl
    brew install --cask docker
    ```
3. Enable Docker Desktop and ensure it’s running (for Compose/Kubernetes demos).
4. Optional docs/dev tooling (for make protos, docs, etc.):
    ```bash
    brew install make
    ```

**Debian/Ubuntu (root or sudo)**:


1. Install Python and build tools:
    ```bash
    sudo apt-get update && \
      sudo apt-get install -y python3 python3-venv python3-pip make
    ```
2. Install Docker Engine and Compose plugin:
    ```bash
    sudo apt-get install -y docker.io docker-compose-plugin
    ```
3. Install kubectl (vendor instructions may vary):
    ```bash
    sudo snap install kubectl --classic  # if Snap is available
    ```
4. Use Docker without sudo (new shell required):
    ```bash
    sudo usermod -aG docker $USER
    newgrp docker
    ```

**Notes and caveats**:


- If your environment uses a proxy or corporate CA, ensure Docker and Python trust your CA.

## 4.3.2 Local Development (Single Node)

Run the core control plane services (Router, Registry, Scheduler) on localhost for fast iteration. 

Option A — Python SDK only (connect to an existing control plane):


1. Create a virtual environment:
    ```bash
    python3 -m venv venv && \
        . venv/bin/activate
    ```
2. Install SDK + dev dependencies:
    ```bash
    pip install -e .[dev]
    ```
3. Generate Python protobuf stubs:
    ```bash
    make protos
    ```
4. Sanity check SDK wiring:
    ```bash
    sw4rm-doctor
    ```

**Option B — Start local control plane via Docker Compose**:


1. Start the stack from the repository root. It includes the A2A gateway, so
   Compose stops with an error unless `A2A_API_KEY` is set.
    ```bash
    export A2A_API_KEY="$(openssl rand -hex 32)"
    docker compose up --build -d
    ```
2. Ask the health service of the Router, the Registry and the Scheduler. Each line must
   end with `True`. A service that does not answer within 30 seconds is an error. This
   needs the package `grpcio`, which the virtual environment from Option A has.
    ```bash
    python - <<'PY'
    import grpc

    for name, port in (("Router", 50051), ("Registry", 50052), ("Scheduler", 50053)):
        check = grpc.insecure_channel(f"localhost:{port}").unary_unary("/grpc.health.v1.Health/Check")
        # An empty request asks for the whole service. The answer 08 01 means SERVING.
        print(name, check(b"", timeout=30, wait_for_ready=True) == b"\x08\x01")
    PY
    ```
3. Point the SDK at them with the environment variables below.

To run without Docker, start the same three services as local processes. Keep the
virtual environment from Option A active:

```bash
cd sdks/py_sdk/reference-services
bash start_services.sh --local
```

### 4.3.2.1 Python: connecting to Router and Registry

Ensure stubs are generated before running clients:

```bash
make protos
```

The example below demonstrates:


- Reading endpoints from env via `sw4rm.config.from_env()`.
- Creating gRPC channels.
- Registering an agent, sending a message, and reading an incoming stream.

The reference Router delivers a message to every other agent that has opened a
stream. If there is none, it answers `accepted=False`.

```python title="Runs until stopped"
from sw4rm import constants as C
from sw4rm.clients.registry import RegistryClient
from sw4rm.clients.router import RouterClient
from sw4rm.config import from_env
from sw4rm.envelope import build_envelope
from sw4rm.interceptors import channel_with_interceptors

# Optionally set these in your shell first:
# export SW4RM_ROUTER_ADDR=localhost:50051
# export SW4RM_REGISTRY_ADDR=localhost:50052
# export AGENT_ID=agent-1
# export AGENT_NAME="Agent One"

cfg = from_env()

# Plaintext: the reference services have no TLS of their own. An https:// address
# is refused here, before anything is sent.
registry = RegistryClient(channel_with_interceptors(cfg.endpoints.registry_addr))
router = RouterClient(channel_with_interceptors(cfg.endpoints.router_addr))

registered = registry.register({
    "agent_id": cfg.agent_id,
    "name": cfg.name,
    "description": "Local dev agent",
})
print("Registered:", registered.accepted, registered.reason)

envelope = build_envelope(
    producer_id=cfg.agent_id,
    message_type=C.DATA,
    content_type="text/plain",
    payload=b"hello from local dev",
    correlation_id="6c0367e2-b2fa-464e-a35f-8e2e0e89e07a",
)
sent = router.send_message(envelope)
print("Sent:", sent.accepted, sent.reason)

# Read messages for this agent until interrupted.
try:
    for item in router.stream_incoming(cfg.agent_id):
        print("incoming:", item.msg.payload)
        router.ack_delivery(cfg.agent_id, item.seq, item.msg.message_id)
except KeyboardInterrupt:
    pass
```

## 4.3.3 Build Your Own Images (Local Development)

The repository has no published container images. It ships Dockerfiles and four
Compose stacks. Run every command from the repository root. The images generate
their own protobuf files. The stacks were tested on amd64 only.

| Stack | Services | State | Metrics |
|---|---|---|---|
| Root | Python Router, Registry and Scheduler, and the A2A gateway | Named volumes | 9100-9102 |
| Python | Router, Registry and Scheduler | Named volumes | 9100-9102 |
| JavaScript | Router, Registry and Scheduler | In memory | None |
| Rust | Router, Registry and Scheduler | In memory | None |

All four publish Router on `50051`, Registry on `50052` and Scheduler on
`50053`, so run one at a time. Metrics are on `9100` for Registry, `9101` for
Router and `9102` for Scheduler. A restart of the JavaScript or Rust services
loses their registrations and messages.

Root stack:

```bash
export A2A_API_KEY="$(openssl rand -hex 32)"
docker compose up --build -d
```

Compose needs `A2A_API_KEY` for every command on this stack, including stopping
it. Keep it set, or put it in an untracked `.env` file. The gateway serves HTTP
on `8080`; see the
[gateway README](https://github.com/rahulrajaram/sw4rm/blob/master/a2a_gateway/README.md).

Python stack, without the gateway:

```bash
docker compose -f sdks/py_sdk/reference-services/docker/docker-compose.yml up --build -d
```

JavaScript stack:

```bash
docker compose -f sdks/js_sdk/reference-services/docker/docker-compose.yml up --build -d
```

Rust stack:

```bash
docker compose -f sdks/rust_sdk/reference-services/docker/docker-compose.yml up --build -d
```

To stop a stack, use the same command with `down` in place of `up --build -d`.
Named volumes are kept unless you add `-v`.

## 4.3.4 One Server without Containers

Run each service under a supervisor. This systemd unit starts the Router from a
checkout in `/opt/sw4rm` whose virtual environment holds the SDK and the
requirements of the reference services:

```bash
cd /opt/sw4rm
python3 -m venv venv
venv/bin/pip install -e ".[dev]" -r sdks/py_sdk/reference-services/requirements.txt
venv/bin/python scripts/smoke_protos.py
```

```ini
[Unit]
Description=SW4RM reference Router
After=network.target

[Service]
User=sw4rm
WorkingDirectory=/opt/sw4rm/sdks/py_sdk/reference-services
Environment=REFERENCE_SERVICE_DB_DIR=/var/lib/sw4rm
Environment=ROUTER_PORT=50051
StateDirectory=sw4rm
ExecStart=/opt/sw4rm/venv/bin/python hive/router_service.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

The Registry (`hive/registry_service.py`, `REGISTRY_PORT`) and the Scheduler
(`hive/scheduler_service.py`, `SCHEDULER_PORT`) work the same way.

- **Network:** let only trusted machines reach the ports, with a firewall. If
  traffic leaves a trusted network, put a proxy that terminates TLS and speaks
  HTTP/2 in front of the services.
- **Backup:** stop the service and copy its SQLite file together with the `-wal`
  and `-shm` files next to it.
- **Metrics:** Prometheus text on port 9100 for Registry, 9101 for Router and 9102
  for Scheduler.

## 4.3.5 No High Availability

Run exactly one process of each service. Two processes must not share a SQLite
file, and two Routers do not know each other's queues. If a service stops, agents
must retry until it is back. The state on disk survives a restart; its volume
is the thing to protect.

## 4.3.6 Kubernetes

Use the Helm chart in the repository. It runs one pod per service, each with its
own volume, and needs images that you build and push yourself. Its
[README](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/py_sdk/reference-services/helm/sw4rm-reference-services/README.md)
has the commands and every setting.

In the cluster, agents use the names of the services. For a release `sw4rm` in
the namespace `sw4rm`:

```bash
export SW4RM_ROUTER_ADDR=sw4rm-sw4rm-reference-services-router.sw4rm.svc.cluster.local:50051
export SW4RM_REGISTRY_ADDR=sw4rm-sw4rm-reference-services-registry.sw4rm.svc.cluster.local:50052
```

## 4.3.7 Settings

The Python SDK reads these from the environment:

```bash
export SW4RM_ROUTER_ADDR=localhost:50051
export SW4RM_REGISTRY_ADDR=localhost:50052
export AGENT_ID=agent-1
export AGENT_NAME="Agent"
```

The services read these, among others. The
[service README](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/py_sdk/reference-services/README.md#service-options)
describes all of them.

| Variable | Default | Meaning |
|---|---|---|
| `REGISTRY_PORT`, `ROUTER_PORT`, `SCHEDULER_PORT` | 50052, 50051, 50053 | Port of that service, and where the others look for it |
| `REGISTRY_HOST`, `ROUTER_HOST` | `localhost` | Where the Scheduler finds the other two. Not an address to listen on |
| `REFERENCE_SERVICE_DB_DIR` | `.reference_services_state` in the working directory | Directory of the SQLite files |
| `REFERENCE_METRICS_ENABLED`, `REFERENCE_METRICS_PORT` | on, 9100-9102 | Prometheus metrics |
| `REFERENCE_ROUTER_MAX_QUEUE_SIZE` | 100 | Messages waiting per agent |
| `REFERENCE_ROUTER_MAX_STREAMS` | 200 | Open streams |
| `SW4RM_DELIVERY_LEASE_SECONDS` | 30 | Time until an unacknowledged message is sent again |

## 4.3.8 Troubleshooting


- Python SDK errors about missing protobuf stubs:

  ```bash
  make protos
  ```
- Connection refused/timeouts: verify ports, container logs, and that `SW4RM_*` env vars point to reachable addresses.
- `https://` addresses fail: the services have no TLS.
- A pod that never becomes ready: check that its volume claim is bound.
- Compose + macOS: ensure Docker Desktop is running and file sharing is permitted for the volume mount path.
