# SW4RM Python Reference Services

Registry, Router, Scheduler and coordination servers implemented in Python.

## Quick Start

Commands start from the repository root unless a step says otherwise. A local
checkout needs the generated protobuf stubs first: run `make protos`.

- Docker (Registry, Router, Scheduler)
  ```bash
  cd sdks/py_sdk/reference-services
  ./start_services.sh
  ./stop_services.sh
  ```

- Local Python processes (`--no-wait` returns to the shell)
  ```bash
  cd sdks/py_sdk/reference-services
  ./start_services.sh --local --no-wait
  ./stop_services.sh --local
  ```

- Multi-agent code review, with the services running. It uses the SDK's LLM client.
  ```bash
  cd sdks/py_sdk/reference-services
  python sw4rm_multi_agent.py
  ```

- Coordination server (handoff, workflow, negotiation room; port 50060, which is
  also the SDKs' default logging port: set `COORDINATION_PORT` to run both)
  ```bash
  cd sdks/py_sdk/reference-services
  python -m coordination.server
  ```

Ports: Router 50051, Registry 50052, Scheduler 50053 (env-overridable). Run one
language's services at a time.

## Scheduler and demo agents

The Scheduler plans with the local `claude` CLI, which must be installed and
authenticated. It sends `generate` and `run` commands to agents named `frontend`
and `backend`, and starts no commands itself. This directory has no such agents.
The [JavaScript](../../js_sdk/reference-services/README.md) and
[Rust](../../rust_sdk/reference-services/README.md) reference services include
them, with instructions for running the whole demo. Those agents run commands
only if `SW4RM_DEMO_ALLOW_RUN=1` is set in the agent's own environment.

A run command is one program with arguments (`python3`, `python`, `node`, or
`npm` with `start`, `test` or `run <script>`), without shell syntax, `cd`,
absolute paths or `..`. The agent runs it in its `generated_app` directory, for
example `python3 backend/server.py`. The Scheduler checks both commands first. If
either is not allowed, it logs the reason and sends neither.

The Scheduler accepts CONTROL messages with content type
`application/vnd.sw4rm.scheduler.command+json;v=1`:
`{"schema_version": 1, "to": "scheduler", "stage": ..., "params": {...}}`

- `plan` or `prompt`: `params.prompt` is free-form text. The Scheduler asks the
  LLM for a frontend and a backend prompt and sends both as `generate`. If the
  answer also has run commands for both, it sends `run` once both agents report
  success.
- `run`: `params.commands` (suggestions, as
  `{"backend": {"run_cmd": ...}, "frontend": {"run_cmd": ...}}`) and
  `params.prompt` (guidance) are optional. The LLM decides the commands sent.

## Service options

Optional JWT auth for reference services
- Enable with:
  - `REFERENCE_AUTH_ENABLED=1`
  - `REFERENCE_AUTH_JWT_SECRET=<shared-secret>`
- Optional defaults:
  - `REFERENCE_AUTH_ADMIN_AGENTS=scheduler` (comma-separated list)
  - `REFERENCE_AUTH_POLICY_PATH=/path/to/reference-auth-policy.json`
- `Authorization` token format: `Authorization: Bearer <jwt>` using HS256 claims `sub`, `iat`, and `exp`.
- Minimal policy JSON (optional):
  - `admin_agents`: list of scheduler/admin identities.
  - `method_permissions`: map of method name to allowed actor list (`*` means any authenticated actor).
  - `agent_permissions`: map of actor to method overrides.
- `self_bound_methods`: methods requiring request-target identity match.

Optional per-agent SendMessage rate limiting for the reference services
- Configure with:
  - `REFERENCE_RATE_LIMIT_ENABLED=1`
  - `REFERENCE_RATE_LIMIT_MESSAGES_PER_SECOND=10`
  - `REFERENCE_RATE_LIMIT_BURST_SIZE=10`
  - `REFERENCE_RATE_LIMIT_TARGET_METHODS=SendMessage`
- Limits apply after authentication. With authentication on, each actor is keyed by its verified JWT `sub`. With it off, the key is a valid JWT `sub` if there is one, otherwise the request's actor field (`producer_id` for `SendMessage`).

Structured logging and correlation IDs
- By default, all reference services emit JSON logs for aggregation.
- Configure output format with:
  - `REFERENCE_LOG_FORMAT=json` (default)
  - `REFERENCE_LOG_FORMAT=plain` (human-readable)
- Override level with `REFERENCE_LOG_LEVEL` (for example `DEBUG`, `INFO`, `WARNING`).
- Correlation IDs are extracted from message envelopes and gRPC metadata (`x-correlation-id`, `correlation-id`, `x-request-id`, `request-id`).
- gRPC interceptors set request-scoped correlation context so logs for one RPC share the same correlation identifier.

Distributed tracing
- Traces are propagated using both gRPC metadata and envelope-sidecar metadata.
- The server-side tracing interceptor reads:
  - OpenTelemetry/`traceparent` headers when present.
  - SW4RM metadata headers (`x-sw4rm-trace-id`, `x-sw4rm-span-id`, optional parent and correlation id).
  - `TraceContext` from `request.msg["_trace_context"]` (envelope payload) when metadata headers are absent.
- Python clients add `_trace_context` to envelopes for Router sends and strip it before protobuf serialization so message schema compatibility is preserved.
- Outbound `SendMessage` RPCs include both generated trace metadata and envelope-sidecar trace context to support hop-by-hop continuity across services.

Prometheus metrics exporter
- Enabled by default on registry/router/scheduler with dedicated ports:
  - Registry: 9100
  - Router: 9101
  - Scheduler: 9102
- Exported endpoint: `http://<host>:<port>/metrics`
- Default metric names:
  - `sw4rm_reference_messages_total`
  - `sw4rm_reference_request_latency_seconds`
  - `sw4rm_reference_rpc_errors_total`
  - `sw4rm_reference_active_connections`
- Configure the exporter with:
  - `REFERENCE_METRICS_ENABLED=0|1` (default `1`)
  - `REFERENCE_METRICS_HOST` (default `0.0.0.0`)
  - `REFERENCE_METRICS_PORT` (service default fallback)
  - `<SERVICE>_METRICS_PORT` (`REGISTRY_METRICS_PORT`, `ROUTER_METRICS_PORT`, `SCHEDULER_METRICS_PORT`)

## Containerized deployment

### Docker images and compose

The Python reference services are packaged as Docker images through these build targets:

- `Dockerfile.registry` → `sw4rm-reference-registry`
- `Dockerfile.router` → `sw4rm-reference-router`
- `Dockerfile.scheduler` → `sw4rm-reference-scheduler`

Build all three images. The build context is the repository root:

```bash
for service in registry router scheduler; do
  docker build -t "sw4rm/reference-$service:0.6.0" \
    -f "sdks/py_sdk/reference-services/docker/Dockerfile.$service" .
done
```

Run the packaged services with compose:

```bash
cd sdks/py_sdk/reference-services
SW4RM_REFERENCE_REGISTRY_IMAGE=sw4rm/reference-registry:0.6.0 \
SW4RM_REFERENCE_ROUTER_IMAGE=sw4rm/reference-router:0.6.0 \
SW4RM_REFERENCE_SCHEDULER_IMAGE=sw4rm/reference-scheduler:0.6.0 \
docker compose -f docker/docker-compose.yml up --build -d
```

Stop stack:

```bash
cd sdks/py_sdk/reference-services
docker compose -f docker/docker-compose.yml down  # add -v to delete the stored state
```

### Kubernetes Helm chart

Install or upgrade the reference control-plane stack with Helm:

```bash
cd sdks/py_sdk/reference-services
helm install sw4rm-reference-services helm/sw4rm-reference-services \
  --namespace sw4rm-reference --create-namespace

# or upgrade
helm upgrade --install sw4rm-reference-services helm/sw4rm-reference-services \
  --namespace sw4rm-reference --create-namespace \
  --set services.registry.image.repository=sw4rm/reference-registry \
  --set services.registry.image.tag=0.6.0 \
  --set services.router.image.repository=sw4rm/reference-router \
  --set services.router.image.tag=0.6.0 \
  --set services.scheduler.image.repository=sw4rm/reference-scheduler \
  --set services.scheduler.image.tag=0.6.0
```

Useful overrides:

- `services.<name>.replicas`
- `services.<name>.image.repository`
- `services.<name>.image.tag`
- `services.<name>.env`
- `global.imagePullSecrets`

Render locally before install:

```bash
helm template sw4rm-reference-services helm/sw4rm-reference-services \
  --values helm/sw4rm-reference-services/values.yaml
```

## Health checks

All three Python reference servers now expose the standard gRPC health protocol:
- Service: `grpc.health.v1.Health`
- Methods: `Check`, `Watch`

Both endpoints report `SERVING` for the local service name and `SERVICE_UNKNOWN` for unregistered service names, matching common Kubernetes and `grpc_health_probe` expectations.

## Graceful shutdown and in-flight request draining

Registry, Router, and Scheduler now support graceful shutdown with connection draining:

- `SIGINT` and `SIGTERM` begin a draining phase via a shared coordinator.
- New RPCs are rejected once draining starts with service-specific shutdown reasons.
- In-flight tracked requests are allowed to complete before gRPC transport shutdown.
- Configure shutdown grace behavior with:

  ```bash
  REFERENCE_SHUTDOWN_GRACE_SECONDS=5.0
  ```

Port conflicts and overrides
- Default ports may be busy if another stack is running.
- Local scripts now preflight ports and exit with a clear message.
- Override ports via environment variables:
  - `REGISTRY_PORT=55052 ROUTER_PORT=55051 ./start_services.sh --local`

## Configuration and hot-reload

The Python reference services read runtime settings from environment variables and
optionally a JSON/TOML config file. `file` mode supports hot reload by watching
the config file and applying supported values at runtime.

Runtime resolution precedence:

1. service-specific environment variables
2. service-specific fields in config file (or top-level service section)
3. global config file values
4. static defaults

Supported environment variables:

- `REFERENCE_CONFIG_BACKEND` (`file`/`env`/`etcd`/`consul`; `file` default)
- `REFERENCE_CONFIG_FILE` (path to config file when using `file` backend)
- `REFERENCE_CONFIG_RELOAD_SECONDS`
- `REFERENCE_SERVICE_DB_DIR`
- `REFERENCE_REGISTRY_HEARTBEAT_TIMEOUT_SECONDS`
- `REFERENCE_REGISTRY_CLEANUP_INTERVAL_SECONDS`
- `REFERENCE_ROUTER_MAX_QUEUE_SIZE`
- `REFERENCE_ROUTER_MAX_STREAMS`
- `REFERENCE_SHUTDOWN_GRACE_SECONDS`
- `REGISTRY_HOST`, `ROUTER_HOST`, `SCHEDULER_HOST`
- `REGISTRY_PORT`, `ROUTER_PORT`, `SCHEDULER_PORT`
- `REGISTRY_DB_PATH`, `ROUTER_DB_PATH`, `SCHEDULER_DB_PATH`

Example config file (`reference-config.json`):

```json
{
  "global": {
    "host": "localhost",
    "port": 50050,
    "heartbeat_timeout_seconds": 300,
    "cleanup_interval_seconds": 60,
    "max_queue_size": 100,
    "shutdown_grace_seconds": 5,
    "db_path": "/var/lib/sw4rm/reference.sqlite3"
  },
  "services": {
    "registry": {
      "port": 50052,
      "heartbeat_timeout_seconds": 120,
      "db_path": "/var/lib/sw4rm/registry.sqlite3"
    },
    "router": {
      "port": 50051,
      "max_queue_size": 200,
      "max_streams": 200,
      "host": "127.0.0.1",
      "db_path": "/var/lib/sw4rm/router.sqlite3"
    }
  },
  "scheduler": {
    "port": 50053,
    "db_path": "/var/lib/sw4rm/scheduler.sqlite3"
  }
}
```

`etcd` and `consul` backends are accepted as placeholders and currently log a warning while falling back to file-backed config.

### Connection limits

Every open `StreamIncoming` call occupies a Router thread, and so does every
`WaitForDecision` call that is waiting on the coordination server. Both are
limited, and other calls such as `AckDelivery` have threads of their own. A call
above the limit fails with `RESOURCE_EXHAUSTED`.

| Limit | Default | Setting |
|---|---|---|
| Open Router streams, one per connected agent | 200 | `REFERENCE_ROUTER_MAX_STREAMS` or `max_streams` |
| Waiting `WaitForDecision` calls | 200 | `COORDINATION_MAX_WAITERS` or `--max-waiters` |

Changing either needs a restart.

## What’s Included

- Services: `hive/registry_service.py`, `hive/router_service.py`, `hive/scheduler_service.py`
- Coordination server: `coordination/server.py`
- Example: `sw4rm_multi_agent.py`
- Compose: `docker/docker-compose.yml`
- Dockerfiles: `docker/Dockerfile.registry`, `docker/Dockerfile.router`, `docker/Dockerfile.scheduler`
- Helm chart: `helm/sw4rm-reference-services`
- Helpers: `start_services.sh`, `stop_services.sh`

## Notes

- The protobuf stubs are not in Git. `make protos` generates them for a local
  checkout, and the Docker build generates its own. `start_services.sh --local`
  installs the SDK in editable mode if it is missing.

## Persistence

- Registry/Router/Scheduler now use SQLite-backed persistence by default so pending
  queue rows, registered agents, tasks, and activity entries survive process restarts.
- DB files default to `.reference_services_state/*.sqlite3` in the process working
  directory.
- Override each service DB path with environment variables:
  - `REFERENCE_SERVICE_DB_DIR` (shared default directory)
  - `REGISTRY_DB_PATH`
  - `ROUTER_DB_PATH`
  - `SCHEDULER_DB_PATH`

- The Router keeps each queued message in its database until the consumer
  acknowledges it with `AckDelivery`. A message that is not acknowledged within
  `SW4RM_DELIVERY_LEASE_SECONDS` (default 30) is delivered again, as it is when
  the consumer opens a new stream or the Router restarts. Consumers must expect
  repeats, and should acknowledge a message they cannot process with
  `DELIVERY_ACK_OUTCOME_PERMANENT_FAILURE` so it is not retried.
- `REFERENCE_ROUTER_MAX_QUEUE_SIZE` limits how many messages may wait for one
  agent. New messages above the limit are dropped for that agent; messages
  already accepted are kept.

## Troubleshooting

- ImportError (`sw4rm`, or a `_pb2` module): run `make protos` and install the SDK
  ```bash
  make protos
  pip install -e sdks/py_sdk
  ```
