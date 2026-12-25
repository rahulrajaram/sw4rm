# SW4RM Rust Reference Services

Minimal Registry, Router, and Scheduler services implemented in Rust using tonic/prost.

**These services check nobody's identity, and every agent can receive every message.** Anybody
who can reach a port can send, read and register as any agent. They listen on this machine
only. Set `REFERENCE_BIND_HOST` (for example to `0.0.0.0`) only in a network that you trust.

## Quick Start

Local, with a Rust toolchain:

```bash
cd sdks/rust_sdk/reference-services
./start_services.sh --local     # Ctrl+C stops them; --no-wait returns at once
./stop_services.sh --local
```

With Docker Compose:

```bash
cd sdks/rust_sdk/reference-services
./start_services.sh
./stop_services.sh
```

With `--local`, the start script waits until each service listens, and fails if one does
not start. With Docker it does not wait for the scheduler: check `docker compose ps`. The stop
script stops only what the start script of this directory started. Tested on Linux x86-64.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `ROUTER_PORT`, `REGISTRY_PORT`, `SCHEDULER_PORT` | 50051, 50052, 50053 | Ports; use other ones to run a second stack |
| `COORDINATION_PORT` | 50060 | Port of the coordination server |
| `REFERENCE_BIND_HOST` | `127.0.0.1` | IP address to listen on |
| `REFERENCE_ROUTER_MAX_QUEUE_SIZE` | 100 | Messages that may wait for one agent |
| `SW4RM_DELIVERY_LEASE_SECONDS` | 30 | Time to acknowledge a delivery before it is repeated |
| `RUST_LOG` | `info` | Log level. The coordination server ignores it: use its `--verbose` option |

An unusable value is an error. Every service answers the standard gRPC health check.

## What the services do

All state is in memory. **A restart loses registrations, queued messages, tasks, handoffs
and workflows.** For messages that survive a restart, use the Python reference router.

- **Router.** An agent has a queue from its first `StreamIncoming` on, also while it is
  away. Each message goes to the queues of all agents except its producer. The answer says
  how many queues took it: `NO_ROUTE` when there is no agent, `BUFFER_FULL` when all queues
  are full, and the number of skipped agents when some are.
  - A delivery is repeated on the agent's next stream, or after the lease, until
    `AckDelivery` records it. There is no limit and no dead letter queue. An agent with
    1,000 unacknowledged deliveries gets no new ones until it acknowledges some.
  - An ACK message goes only to the producer of the message that it is about.
  - A message that nobody received within its `ttl_ms` is dropped, and its producer gets a
    `FAILED` ACK with `ttl_expired`.
  - The router does not deduplicate. Messages can have up to 4 MiB.
- **Registry.** Keeps an agent until it deregisters. Missed heartbeats remove nobody.
- **Scheduler.** Records tasks. It does not start them, and nobody is told about a
  preemption or shutdown request. It is also an agent of the demo below, so it receives
  every message and counts as a recipient. When the router stops, it connects again.
- **Coordination server** (`cargo run --bin coordination-service`). Handoffs, workflows and
  negotiation rooms. Only the target can accept a handoff, so `accepting_agent` must be its
  ID. The server does not run workflow nodes: report a finished one with `ResumeWorkflow`.
  It decides about no artifact, and there is no RPC to record a decision. A coordinator in
  the server's process records it with `NegotiationRoomServiceImpl::store_decision`.

`cargo run --bin start-services` runs only the router and the registry, in one process.

## LLM Client/Server Demo

This mirrors the Python demo with two agents (frontend, backend). All orchestration is via CONTROL messages and all LLM calls use the local `claude` CLI.

- Paths
  - Code: binaries `backend-agent` and `frontend-agent`; generated outputs under `sdks/rust_sdk/reference-services/agents/generated_app/{backend,frontend}`.

- Behavior (CONTROL-only)
  - Agents subscribe to Router and react to `application/vnd.sw4rm.scheduler.command+json;v=1`.
  - `stage=generate`, and `plan`, `prompt` and a `run` without commands at the scheduler, call `claude`. **Each call can cost money**, and any producer can cause one, so they are off by default. Set `SW4RM_DEMO_ALLOW_LLM=1` for the agents and the scheduler to allow them; otherwise the agents report `llm_disabled` and the scheduler logs that it refused.
  - `stage=generate`: invoke `claude` with the prompt; write files under the respective `generated_app` subdir. Without the `claude` CLI, or without files in its answer, the agent writes a minimal app instead.
  - `stage=run`: confirm/adjust a suggested `cmd` via `claude`, execute from `./generated_app`, write `.service.pid` and `service.log`.
    - Off by default: any producer can send this command, so `confirm` in the message is not your approval. Start the agent with `SW4RM_DEMO_ALLOW_RUN=1` to allow it; otherwise it reports `run_disabled` and starts nothing.
    - Only `python3`, `python`, `node` with a file inside `generated_app` and without interpreter options, or `npm start`, `npm test` and `npm run <script>`. **Whoever can send messages can still run code when this is on**, because the same senders decide what the files contain.

- Run (local)
  - Start services (Router, Registry, Scheduler):
    - `cd sdks/rust_sdk/reference-services && SW4RM_DEMO_ALLOW_LLM=1 ./start_services.sh --local`
  - In two terminals, start agents from the same directory:
    - `cargo run --bin backend-agent`
    - `cargo run --bin frontend-agent`
    - Prefix both with `SW4RM_DEMO_ALLOW_LLM=1`, and with `SW4RM_DEMO_ALLOW_RUN=1` for the run trigger.
  - Send a prompt or run trigger:
    - `cargo run --bin prompter -- --file agents/plan_prompt.txt`
    - `cargo run --bin prompter -- --file agents/run_trigger.txt`

- Requirements
  - Install and authenticate the `claude` CLI; agents invoke: `claude -p "<prompt>" --output-format stream-json --verbose`.
  - Ports: Router 50051, Registry 50052, Scheduler 50053 (env-overridable).
