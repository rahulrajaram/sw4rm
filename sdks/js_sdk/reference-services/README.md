# SW4RM JavaScript Reference Services

Minimal Registry, Router, and Scheduler services implemented with the JS SDK (TypeScript).

## Quick Start

Commands start from the repository root.

- Local (Node >= 20)
  ```bash
  cd sdks/js_sdk
  npm ci
  cd reference-services
  ./start_services.sh --local --no-wait
  ./stop_services.sh --local
  ```

- Docker
  ```bash
  cd sdks/js_sdk/reference-services
  ./start_services.sh
  ./stop_services.sh
  ```

Ports: Router 50051, Registry 50052, Scheduler 50053.

## What to know before you use them

- They are for development. Nothing checks who a caller is, and connections are not encrypted: any caller can use any
  agent ID, read its messages and send in its name. So the services accept connections from this machine only. Set
  `REFERENCE_BIND_HOST=0.0.0.0` to open them to the network; the Docker images do that inside the container, and
  Compose publishes the ports on `127.0.0.1`.
- The router gives each message to every agent that has ever opened a stream, except the producer. Agents must check
  who a message is for. An ACK goes only to the producer of the message it is for.
- `accepted=true` means that the router queued the message. The reason says for how many agents, and how many it skipped
  because their queue was full. With `accepted=false` it is queued for nobody.
- An agent acknowledges each delivery with `ackDelivery` or `ackStreamItem`. Otherwise the router delivers it again
  after 30 seconds or when the agent opens a new stream. An agent with 1000 unacknowledged deliveries gets no more
  until it acknowledges some, and then its queue fills up.
  Agents must therefore recognize repeated messages.
- A message that expires (`ttl_ms`) before delivery is dropped. If no agent received it, its producer gets a FAILED ACK
  noted `ttl_expired`, provided that it has opened a stream and its queue is not full.
- Registrations, messages, handoffs, workflows and negotiation rooms are kept in memory only. A restart loses them. An
  agent must then register again: `heartbeat` returns false for an agent that the registry does not know.
- The registry never removes an agent that stops sending heartbeats.
- The scheduler records tasks. It does not send them to agents, and its activity buffer is always empty.

## Coordination server

Handoffs, workflows and negotiation rooms are a separate server on port 50060. The start scripts and Compose do not
start it:

```bash
cd sdks/js_sdk/reference-services
npx tsx src/coordination/server.ts
```

- It records proposals and votes. It does not decide: a room has a decision only if a coordinator inside the server's
  process stores one with `storeDecision`, because the protocol has no call for that. Otherwise `WaitForDecision` ends
  with `DEADLINE_EXCEEDED`.
- It keeps the state of workflows. It does not run nodes or triggers. `ResumeWorkflow` marks a node as completed.
- `CancelDelegation` is not implemented.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `ROUTER_PORT`, `REGISTRY_PORT`, `SCHEDULER_PORT` | 50051, 50052, 50053 | Ports. Set the same ones for `stop_services.sh`. |
| `COORDINATION_PORT` | 50060 | Port of the coordination server |
| `REFERENCE_BIND_HOST` | `127.0.0.1` | Address to listen on |
| `REFERENCE_ROUTER_MAX_QUEUE_SIZE` | 100 | Messages that can wait for each agent |
| `SW4RM_DELIVERY_LEASE_SECONDS` | 30 | Time to acknowledge a delivery before it is repeated |
| `REFERENCE_SHUTDOWN_GRACE_SECONDS` | 5 | Time for calls in progress when a service is stopped |

All services answer the standard gRPC health check (`grpc.health.v1.Health/Check`). A service that cannot listen on its
port exits with status 1. The stop script stops only the processes that the start script recorded.

## What’s Included

- Sources: `src/registry-service-proper.ts`, `src/router-service-proper.ts`, `src/scheduler-service.ts`,
  `src/coordination/`
- Compose: `docker/docker-compose.yml`
- Dockerfiles: `docker/Dockerfile.registry`, `docker/Dockerfile.router`, `docker/Dockerfile.scheduler`
- Helpers: `start_services.sh`, `stop_services.sh`

## Notes

- Docker: the images contain the JS SDK from `sdks/js_sdk` and run the services with `tsx`. The build context is the
  repository root.
- Local: `start_services.sh --local` will install dependencies if `node_modules` is absent.

## LLM Client/Server Demo

This mirrors the Python demo with two agents (frontend, backend). All orchestration is via CONTROL messages and all LLM calls use the local `claude` CLI.

- Paths
  - Code: `sdks/js_sdk/reference-services/agents/`
  - Generated outputs: `sdks/js_sdk/reference-services/agents/generated_app/{backend,frontend}` (ignored by Git)

- Behavior (CONTROL-only)
  - Agents subscribe to Router and react to `application/vnd.sw4rm.scheduler.command+json;v=1`.
  - `stage=generate`: invoke `claude` with the prompt; write files under the respective `generated_app` subdir.
    This, and anything else that calls `claude`, needs `SW4RM_DEMO_ALLOW_LLM=1` in the environment of the agent or
    scheduler, because any sender could otherwise spend your money. Without it the agent reports `llm_disabled`.
  - `stage=run`: confirm/adjust a suggested `cmd` via `claude`, execute from `./generated_app`, write `.service.pid` and `service.log`.
    An agent does this only if `SW4RM_DEMO_ALLOW_RUN=1` is set in its own environment. Otherwise it reports `run_disabled`
    and starts nothing. The `confirm` flag in a message is not approval, because anyone who can reach the router can send it.
    A command is `python3`, `python` or `node`, followed by a file in `generated_app` and plain arguments, or
    `npm start`, `npm test` or `npm run <script>` with arguments after `--`. Options before the file, shell syntax,
    absolute paths, `..` and links out of `generated_app` are refused.
  - These rules do not make a run safe. With both settings on, whoever can send messages can have code written and
    started as your user.

- Run (local)
  - Start services (Router, Registry, Scheduler) as in Quick Start. Run the commands below in
    `sdks/js_sdk/reference-services`.
  - In two terminals, start agents. Set `SW4RM_DEMO_ALLOW_LLM=1` (also for the scheduler) and `SW4RM_DEMO_ALLOW_RUN=1`
    only where you accept that messages can call the LLM and start programs, such as a machine without other users:
    - `npx tsx agents/backend_agent.ts`
    - `npx tsx agents/frontend_agent.ts`
  - Send a prompt or run trigger:
    - `npx tsx agents/prompter.ts --file agents/plan_prompt.txt`
    - `npx tsx agents/prompter.ts --file agents/run_trigger.txt`

- Requirements
  - Install and authenticate the `claude` CLI; agents invoke: `claude -p "<prompt>" --output-format stream-json --verbose`.
  - Ports: Router 50051, Registry 50052, Scheduler 50053 (env-overridable).
