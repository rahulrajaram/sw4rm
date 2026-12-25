# A2A Gateway for SW4RM

Expose SW4RM-managed agents via the [A2A (Agent-to-Agent) protocol](https://a2a-protocol.org/). External A2A clients see standard A2A Agent Cards and task lifecycle; internally, SW4RM handles scheduling, persistence, and negotiation.

## Architecture

```
A2A Client ──── A2A Protocol ────► A2A Gateway ──── SW4RM Protocol ────► SW4RM Services
  (any A2A       (HTTP/JSON-RPC)    (this module)    (gRPC/protobuf)     Registry 50052
   agent)                                                                 Router   50051
                                                                          Scheduler 50053
```

## Quick Start

### Local (Python)

```bash
# 1. Start SW4RM services
./quickstart.sh

# 2. Start A2A gateway
python -m a2a_gateway.server --http-port 8080

# 3. Get the gateway's Agent Card
curl http://localhost:8080/.well-known/agent.json

# 4. JSON-RPC: Get Agent Card
curl -X POST http://localhost:8080/ \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"GetAgentCard","params":{},"id":1}'

# 5. JSON-RPC: Send a message
curl -X POST http://localhost:8080/ \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"SendMessage","params":{"message":{"role":"user","parts":[{"text":{"text":"Hello"}}],"metadata":{"sw4rm.target_agent":"my-agent"}}},"id":2}'

# 6. JSON-RPC: Get task status
curl -X POST http://localhost:8080/ \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"GetTask","params":{"task_id":"<task-id>"},"id":3}'
```

### Docker

The container listens on all interfaces so that its published port works, which
requires a bearer token. Compose stops with an error if `A2A_API_KEY` is unset.

```bash
export A2A_API_KEY="$(openssl rand -hex 32)"
docker compose up --build -d
curl http://localhost:8080/.well-known/agent.json
curl -X POST http://localhost:8080/ \
  -H "Authorization: Bearer $A2A_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"GetAgentCard","params":{},"id":1}'
```

Compose needs the variable for every command, including `docker compose down`.
Keep it exported or put it in an untracked `.env` file.

## Authentication

| Setting | Effect |
|---------|--------|
| `A2A_API_KEY` | One bearer token. Its calls use the producer ID `a2a-gateway`. |
| `A2A_AUTH_TOKENS` | JSON object mapping each token to a producer ID. Takes precedence over `A2A_API_KEY`. |
| `A2A_HTTP_HOST` or `--http-host` | Bind address, `127.0.0.1` by default. Any non-loopback address requires a token. |

With a token configured, every POST needs `Authorization: Bearer <token>`. The
Agent Card at `/.well-known/agent.json` stays public.

With no token and a loopback address, any local process can call the gateway, as
the producer `a2a-gateway`. In this mode the gateway answers 403 to requests that
have an `Origin` header or a `Host` that is not loopback, so a web page cannot use it.

## Mapping

| A2A Operation | SW4RM Operation |
|---------------|----------------|
| SendMessage | Router.SendMessage, then Scheduler.SubmitTask if the router accepted it |
| GetTask | Lookup in the gateway's own task store (in-memory or SQLite) |
| CancelTask | Scheduler.RequestPreemption |
| GetAgentCard | None: a card made by the gateway. The Registry is not queried |

### How the target agent is chosen

`sw4rm.target_agent` in the A2A message metadata names the agent. SW4RM's Envelope
has no destination field, and the reference routers send each message to every known
agent except the producer. The gateway therefore puts the target in the payload,
and **every agent must ignore messages addressed to another one**. This is a
convention, not private delivery: other agents can read the message.

The envelope has type `DATA`, content type `application/json`, and the task ID as
its correlation ID and idempotency token. Its payload is:

```json
{
  "to": "my-agent",
  "a2a_task_id": "<task-id>",
  "role": "user",
  "parts": [{"text": {"text": "Hello"}}],
  "message_id": "<A2A message ID>"
}
```

### What task states mean

- `working`: the router queued the message for at least one agent. The router does
  not say which agents, so this does not prove that the target received it.
- `failed`: the router rejected the message or could not be reached, for example
  because it knows no other agent. The status message gives the reason.
- `canceled`: the scheduler recorded the preemption. It does not notify the agent,
  so work may continue. If the scheduler refuses, the state stays as it was and the
  status message says why.

Agents' replies do not reach the gateway, so a task never becomes `completed`.

## Agent Card Generation

The card's `url` is where clients send JSON-RPC requests. By default it is the bind
address and `--http-port`, which works only on the same machine. Set `--public-url`
or `A2A_PUBLIC_URL` when clients come through a published port, a proxy or another
host. Compose uses `http://localhost:8080` unless you set `A2A_PUBLIC_URL`. A card
for a single agent has the same `url`; name the agent in `sw4rm.target_agent`.

`agent_card.py` converts a SW4RM agent descriptor to an A2A Agent Card as follows.
`GetAgentCard` with an `agent_id` only fills in the name, because the gateway does
not read the Registry yet.

| SW4RM Field | A2A Field |
|-------------|-----------|
| agent_id | name |
| description | description |
| capabilities | skills[].tags |
| modalities_supported | supportedContentTypes |
| Activity Buffer | capabilities.stateTransitionHistory = true |

## Status

Current capabilities:

- HTTP server with `.well-known/agent.json` endpoint
- JSON-RPC 2.0 transport (SendMessage, GetTask, CancelTask, GetAgentCard)
- In-memory task store, and a SQLite store for code that embeds the adapter
- Docker Compose integration with health checks

Current limitations:

- No results: agents' replies and artifacts are not returned to A2A clients
- No gRPC binding: only HTTP is served
- No SSE streaming (capabilities.streaming = false)
- No push notification support
- No A2A authentication scheme negotiation

## Files

| File | Description |
|------|-------------|
| `a2a.proto` | A2A protocol proto3 definitions (subset for MVP) |
| `agent_card.py` | SW4RM AgentDescriptor → A2A AgentCard conversion |
| `adapter.py` | Core A2A↔SW4RM operation mapping + TaskStore/SqliteTaskStore |
| `server.py` | HTTP/JSON-RPC server entry point |
| `test_adapter.py` | Unit tests for the adapter and task stores |
| `test_delivery.py` | HTTP requests through the real reference router and scheduler |
| `test_server_auth.py` | HTTP authentication and bind address tests |
| `test_compose.py` | Checks the gateway's Docker Compose settings |
| `Dockerfile` | Container image for the gateway |
| `requirements.txt` | Python dependencies |
