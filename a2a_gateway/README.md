# A2A Gateway for SW4RM

Send messages to SW4RM agents over HTTP and follow them as tasks. The gateway offers a
small subset of the [A2A (Agent2Agent) protocol](https://a2a-protocol.org/): an Agent Card
and the JSON-RPC methods `SendMessage`, `GetTask`, `CancelTask` and `GetAgentCard`.

**Standard A2A client libraries do not work with it.** The methods and field names follow
[`a2a.proto`](a2a.proto) in this directory, not a released A2A version, so the card
names no protocol version. For example, A2A 0.3 clients call `message/send` and read
`/.well-known/agent-card.json`, which the gateway does not have. Send requests as shown below.

## Architecture

```
A2A Client ──── A2A Protocol ────► A2A Gateway ──── SW4RM Protocol ────► SW4RM Services
  (HTTP           (HTTP/JSON-RPC)   (this module)    (gRPC/protobuf)     Registry 50052
   client)                                                                Router   50051
                                                                          Scheduler 50053
```

## Quick Start

### Local (Python)

```bash
# 1. Start SW4RM services
./quickstart.sh --local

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
Agent Card at `/.well-known/agent.json` and the health check stay public. A blank token
or one with spaces around it stops the start with an error. An empty `A2A_API_KEY`
counts as not set.

Agents answer the producer of a message, so the gateway opens a router stream for each
producer ID above. Do not use the ID of a real agent, or of another gateway on the same
router: they would take each other's messages.

With no token and a loopback address, any local process can call the gateway, as
the producer `a2a-gateway`. In this mode the gateway answers 403 to requests that
have an `Origin` header or a `Host` that is not loopback, so a web page cannot use it.

## Mapping

| A2A Operation | SW4RM Operation |
|---------------|----------------|
| SendMessage | Router.SendMessage, then Scheduler.SubmitTask if the router accepted it |
| GetTask | Lookup in the gateway's own task store, which agents' ACKs update |
| CancelTask | Scheduler.RequestPreemption, as a request to the agent |
| GetAgentCard | None: a card made by the gateway. The Registry is not queried |

### How the target agent is chosen

`sw4rm.target_agent` in the A2A message metadata names the agent. SW4RM's Envelope
has no destination field, and the reference routers send each data message to every known
agent except the producer. The gateway therefore puts the target in the payload,
and **every agent must ignore messages addressed to another one**. This is a
convention, not private delivery: other agents can read the message.

The envelope has type `DATA`, content type `application/json`, and the task ID as its
message ID, correlation ID and idempotency token. Its payload is:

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

Only the target agent moves a task on, with the
[application ACKs](../documentation/protocol/acks.md) it sends for the message.

| State | Meaning |
|-------|---------|
| `submitted` | The router queued the message for at least one agent. It does not say which |
| `working` | The target sent RECEIVED or READ |
| `completed` | The target sent FULFILLED |
| `rejected` | The target sent REJECTED |
| `canceled` | The target sent FAILED with `FORCED_PREEMPTION` |
| `failed` | The target sent FAILED or TIMED_OUT, the message was not queued, or time ran out |

The status message has the note of the ACK or the reason. An agent sends its result as a
message with the same correlation ID; the gateway adds it to `artifacts`. Send the result
before the final ACK, so that a client that sees `completed` also sees the result.

A finished task never changes state. Two limits end tasks that get no answer, both counted
from `SendMessage`. A late ACK is logged and ignored.

| Option | Default | The task fails if |
|--------|---------|-------------------|
| `--ack-timeout` | 10 s | The target sent no ACK |
| `--task-timeout` | 300 s | The target sent no final ACK. Never shorter than `--ack-timeout` |

After such a failure the agent may still do the work. Raise the limits for slow agents.

`CancelTask` asks; it does not stop the agent. The reference scheduler only records the
request and does not tell the agent. The state stays as it was and the status message says
what happened to the request.

### Limits

- A request has at most 4 MiB, 64 KiB of headers and 64 levels of nested JSON.
- At most 100 connections are open. When all are taken, the gateway logs and closes new ones.
- A client may pause for 10 s while it sends. A SW4RM service must answer within 10 s.
- Tasks are kept in memory: at most 10,000 tasks and 64 MiB. The oldest finished tasks make
  room. If only unfinished tasks are left, `SendMessage` answers HTTP 503.
- **Tasks are lost when the gateway stops.** An old task ID is then "not found". Code that
  embeds the gateway can pass a `SqliteTaskStore`; it keeps every task until you delete it.

### Health

`GET /healthz` answers 200 while the router is connected and the gateway's streams
from it are open, and 503 otherwise. Compose uses it. For a moment at startup it can answer
200 before the streams are open; a request that comes then waits for its stream.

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

## Status

Not supported:

- The method and field names of released A2A versions, see the top of this page
- The [SW4-015 binding](../documentation/protocol/extensions/SW4-015-a2a-gateway-binding.md), which is a draft
- Streaming, push notifications, state history and blocking calls: `SendMessage` returns at once
- Continuing a task with a second message
- gRPC: only HTTP is served. The port 50054 and `--port` of 0.6.0 are gone; use `--http-port`
- TLS. Use a proxy, and set `--public-url` to its address

## Files

| File | Description |
|------|-------------|
| `a2a.proto` | A2A protocol proto3 definitions (subset for MVP) |
| `agent_card.py` | SW4RM AgentDescriptor → A2A AgentCard conversion |
| `inbox.py` | Receives ACKs and replies from the router |
| `adapter.py` | Core A2A↔SW4RM operation mapping + TaskStore/SqliteTaskStore |
| `server.py` | HTTP/JSON-RPC server entry point |
| `test_adapter.py` | Unit tests for the adapter and task stores |
| `test_delivery.py` | HTTP requests through the real reference router and scheduler |
| `test_task_states.py` | Task states, replies, timeouts and health |
| `test_hostile_requests.py` | Malformed, slow and hostile clients |
| `test_server_auth.py` | HTTP authentication and bind address tests |
| `test_compose.py` | Checks the gateway's Docker Compose settings |
| `Dockerfile` | Container image for the gateway |
| `requirements.txt` | Python dependencies |
