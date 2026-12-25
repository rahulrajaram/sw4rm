# SW4RM JavaScript Reference Services

Minimal Registry, Router, and Scheduler services implemented with the JS SDK (TypeScript).

## Quick Start

Commands start from the repository root.

- Local (Node >= 20). The services use the built SDK, so build it first.
  ```bash
  cd sdks/js_sdk
  npm ci
  npm run build:esm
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

Ports: Router 50051, Registry 50052, Scheduler 50053. Run one language at a time.
Registrations and messages are kept in memory only, so a restart loses them.

Port conflicts
- Local scripts now preflight ports and exit with a clear message if busy.
- Resolve by stopping other stacks or using the Docker variant and editing `docker/docker-compose.yml` to change host ports.

## What’s Included

- Sources: `src/registry-service-proper.ts`, `src/router-service-proper.ts`, `src/scheduler-service.ts`
- Compose: `docker/docker-compose.yml`
- Dockerfiles: `docker/Dockerfile.registry`, `docker/Dockerfile.router`, `docker/Dockerfile.scheduler`
- Helpers: `start_services.sh`, `stop_services.sh`

## Notes

- Docker: the images build the JS SDK from `sdks/js_sdk` and run the services with `tsx`. The build context is the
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
  - `stage=run`: confirm/adjust a suggested `cmd` via `claude`, execute from `./generated_app`, write `.service.pid` and `service.log`.
    An agent does this only if `SW4RM_DEMO_ALLOW_RUN=1` is set in its own environment. Otherwise it reports `run_disabled`
    and starts nothing. The `confirm` flag in a message is not approval, because anyone who can reach the router can send it.
    Commands must be `python3`, `python`, `node` or `npm` with plain arguments: no shell syntax, absolute paths or `..`.
    `npm` accepts only `start`, `test` and `run <script>`.

- Run (local)
  - Start services (Router, Registry, Scheduler) as in Quick Start. Run the commands below in
    `sdks/js_sdk/reference-services`.
  - In two terminals, start agents. Set `SW4RM_DEMO_ALLOW_RUN=1` for each one only where you accept that messages can
    start programs, such as a machine without other users:
    - `npx tsx agents/backend_agent.ts`
    - `npx tsx agents/frontend_agent.ts`
  - Send a prompt or run trigger:
    - `npx tsx agents/prompter.ts --file agents/plan_prompt.txt`
    - `npx tsx agents/prompter.ts --file agents/run_trigger.txt`

- Requirements
  - Install and authenticate the `claude` CLI; agents invoke: `claude -p "<prompt>" --output-format stream-json --verbose`.
  - Ports: Router 50051, Registry 50052, Scheduler 50053 (env-overridable).
