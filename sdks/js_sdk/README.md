# SW4RM JavaScript SDK

Reference JavaScript SDK for the SW4RM Agentic Protocol. This is one of five SDKs in this repository (Python, Rust, JavaScript, Elixir, Common Lisp). The 0.7.0 development tree includes the complete canonical wire interface and local coordination helpers.

## Complete wire interface (0.7.0 development target)

`ProtocolClient` provides `call()` and `stream()` for all 15 canonical services
and 57 RPCs. Use proto field names, byte arrays, and decimal strings for full-range
64-bit integers. The client rejects unsafe integer inputs before serialization.
The local handoff, workflow and negotiation-room helpers retain their local APIs.

See the [SDK parity contract](https://github.com/rahulrajaram/sw4rm/blob/npm-v0.7.0/documentation/sdk-parity.md) for message
representations, portable idempotency, local-only helpers and verification.


## Install

```bash
npm install @sw4rm/js-sdk
```

## Running services

The clients connect to services that run separately. The repository has reference services for
development. This starts a registry, a router and a scheduler on this machine:

```bash
git clone --depth 1 --branch npm-v0.7.0 https://github.com/rahulrajaram/sw4rm.git
cd sw4rm/sdks/js_sdk
npm ci
cd reference-services
./start_services.sh --local --no-wait
./stop_services.sh --local   # when you are done
```

They do not check who a caller is. Read [what to know before you use
them](https://github.com/rahulrajaram/sw4rm/blob/npm-v0.7.0/sdks/js_sdk/reference-services/README.md) first. Handoffs,
workflows and negotiation rooms have a separate server, which that page describes. The other
services of the protocol have a client here but no reference server.

## Quick Start

Addresses are `host:port`. Clients also accept `http://host:port`. They refuse
`https://`, because this SDK connects without TLS.

```typescript
import { RegistryClient } from '@sw4rm/js-sdk';

const client = new RegistryClient({ address: 'localhost:50052' });

// Register agent
const answer = await client.registerAgent({
  agent_id: 'my-agent',
  name: 'My Agent',
  description: 'Example agent implementation',
  capabilities: ['example'],
  communication_class: 'STANDARD',
  modalities_supported: ['application/json'],
  reasoning_connectors: ['http://localhost:8080'],
});
if (!answer.accepted) throw new Error(`The registry refused the agent: ${answer.reason}`);

// Send heartbeat
await client.heartbeat('my-agent', 'RUNNING');

// Deregister
await client.deregisterAgent('my-agent', 'Done');
```

## Implementation Status

- ✅ Base gRPC client infrastructure
- ✅ RegistryClient (agent registration, heartbeat, deregistration)
- ✅ LLM clients (Groq, Anthropic, Mock) with adaptive rate limiting
- ✅ TypeScript type definitions
- ✅ Unit tests
- Complete canonical RPC access through `ProtocolClient`

## License

[Apache-2.0](https://github.com/rahulrajaram/sw4rm/blob/npm-v0.7.0/LICENSE)

## Builds

This package ships dual builds for maximum compatibility:

- ESM: `dist/esm` (modern Node, bundlers)
- CommonJS: `dist/cjs` (require)
- Types: `dist/types` for TypeScript and editors

A bundler must leave this package out of the bundle, because it reads its `.proto` files from
its own directory. For example, `esbuild app.ts --bundle --platform=node --external:@sw4rm/js-sdk`.
Install the package where the bundle runs.

## Usage

JavaScript (CommonJS):

```js
const { RouterClient, buildEnvelope, MessageType } = require('@sw4rm/js-sdk');
```

ESM/TypeScript:

```ts
import { RouterClient, buildEnvelope, MessageType } from '@sw4rm/js-sdk';
```

## Quick example: route + ACK

The router gives each message to every agent that has opened a stream, except its producer.
Only an ACK goes to a single agent: the producer of the message it is for.
Say who a message is for in the `to` field of a JSON payload, and ignore messages for others.

```ts
import { once } from 'node:events';
import {
  AckStage, ACKLifecycleManager, MessageType, RouterClient, buildAckEnvelope, buildEnvelope,
  sendMessageWithAck, type StreamItem,
} from '@sw4rm/js-sdk';

const router = new RouterClient({ address: 'localhost:50051' });

// The receiving agent. It may get a message twice, so it remembers what it has done.
const incoming = router.streamIncoming('agent-b');
const done = new Set<string>();

function recipient(payload?: Uint8Array): unknown {
  try {
    return JSON.parse(Buffer.from(payload ?? []).toString())?.to;
  } catch {
    return undefined; // Not JSON, so it names nobody.
  }
}

async function receive(item: StreamItem) {
  const { msg } = item;
  const isMine = msg.message_type === 'DATA' && recipient(msg.payload) === 'agent-b';
  if (isMine && !done.has(msg.message_id)) {
    console.log(`agent-b works on ${msg.message_id}`);
    done.add(msg.message_id);
  }
  if (isMine) {
    const answer = await router.sendMessage(buildAckEnvelope({
      producer_id: 'agent-b',
      correlation_id: msg.correlation_id,
      ack: { ack_for_message_id: msg.message_id, ack_stage: AckStage.FULFILLED },
    }));
    if (!answer.accepted) console.error('agent-a gets no ACK:', answer.reason);
  }
  await router.ackStreamItem('agent-b', item); // Last: if a call above fails, the router delivers again.
}
incoming.on('data', (item: StreamItem) => {
  receive(item).catch((error) => console.error('will be delivered again:', error.message));
});

// The sending agent. ACKs arrive on its own stream.
const replies = router.streamIncoming('agent-a');
replies.on('data', (item: StreamItem) => {
  router.ackStreamItem('agent-a', item).catch((error) => console.error(error.message));
});
await Promise.all([once(incoming, 'metadata'), once(replies, 'metadata')]); // The router knows both.

const message = buildEnvelope({
  producer_id: 'agent-a',
  message_type: MessageType.DATA,
  content_type: 'application/json',
  payload: Buffer.from(JSON.stringify({ to: 'agent-b', hello: 'world' })),
});
const state = await sendMessageWithAck(router, replies, message, new ACKLifecycleManager());
console.log(AckStage[state.stage], state.note ?? '');

for (const stream of [incoming, replies]) stream.on('error', () => {}).cancel();
```

There are two kinds of acknowledgement:

- **An ACK is a message** that tells the producer what became of its message.
  `sendMessageWithAck` returns the first one. Its stage can be `REJECTED` or `FAILED`, so check
  it. After 10 seconds without an ACK it throws a `TimeoutError`; `receivedTimeoutMs` changes
  that. `accepted: true` from `sendMessage` means only that the router queued the message.
- **A delivery acknowledgement** (`ackStreamItem`) tells the router that it can forget the
  message. Do this for every message, also for those you ignore, or your queue fills up.
  The router delivers an unacknowledged message again after 30 seconds, and when you open a new
  stream. The setting is `SW4RM_DELIVERY_LEASE_SECONDS`. If work takes longer, first store the
  message durably, acknowledge it, and then do the work.

When handling fails for a reason that may pass, do not acknowledge the delivery. When it can
never succeed, send an ACK with `AckStage.FAILED` or `REJECTED` and pass `true` as the third
argument of `ackStreamItem`.

A stream ends when the router stops. `createResilientIncomingStream(router, agentId)` opens a new
one each time and emits `data` in the same way. Call its `stop()` when you are done.
[echoAgent.ts](https://github.com/rahulrajaram/sw4rm/blob/npm-v0.7.0/sdks/js_sdk/examples/echoAgent.ts) is a
complete agent.

A router from release 0.6 does not support delivery acknowledgements. The client then warns once
and `ackStreamItem` returns `{ recorded: false }`.

## Deadlines and retries

- A call has 30 seconds unless you set `deadlineMs`. Raise it for `HITLClient.decide`, which waits
  for a person. Streams have no deadline.
- No call is repeated by default, because the first attempt may have done its work. The `retry`
  option of a client allows it for all calls except tool calls. A tool call is repeated only as
  often as `max_retries` in its `policy` says.
- A repeated `sendMessage` sends the same envelope again, with the same `message_id`. The
  specification asks for a new one for each attempt; this is a
  [known deviation](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/release-status.md#known-deviations).

```ts
import { RegistryClient } from '@sw4rm/js-sdk';

const registry = new RegistryClient({
  address: 'localhost:50052',
  deadlineMs: 5_000, // for all attempts together
  retry: { maxAttempts: 3, initialBackoffMs: 200, maxBackoffMs: 2_000, multiplier: 2 },
});
```

## Quorum policy

The runtime-neutral quorum helpers mirror the Python policy contract. They
support minimum votes, a ceiling-based fraction, and require-all rules, with
explicit fail-closed, abstain, and available-votes actions. A critic that the
roster repeats counts once. Building a rule or policy throws if the minimum is
not an integer of at least 0, the fraction is negative or not finite, or the
failure action is unknown:

```ts
import { MinimumFraction, QuorumPolicy, evaluateQuorum } from '@sw4rm/js-sdk';

const votes = [{ criticId: 'critic-1', score: 8 }];
const requestedCritics = ['critic-1', 'critic-2'];
const outcome = evaluateQuorum(votes, requestedCritics,
  new QuorumPolicy(new MinimumFraction(0.5), 'fail_closed'));
if (!outcome.met) console.log(outcome.action);
```

## CONTROL helpers

When using CONTROL-only orchestration flows, use the provided content-types and encoder:

```ts
import { buildEnvelope, MessageType } from '@sw4rm/js-sdk';
import { CT_SCHEDULER_COMMAND_V1, encodeSchedulerCommandV1 } from '@sw4rm/js-sdk';

const payload = encodeSchedulerCommandV1({ stage: 'run', input: { repo: 'demo' } });
const env = buildEnvelope({
  producer_id: 'frontend-agent',
  message_type: MessageType.CONTROL,
  payload,
  content_type: CT_SCHEDULER_COMMAND_V1,
});
// send `env` via RouterClient
```

## Persistence

```ts
import { ActivityBuffer, ACKLifecycleManager, RuntimePersistence } from '@sw4rm/js-sdk';
const buf = new ActivityBuffer();
const acks = new ACKLifecycleManager();
const persist = RuntimePersistence.json('.sw4rm', buf, acks, { autosaveMs: 5000 });
await persist.load();
persist.startAutosave();
```

`PersistentActivityBuffer` stores whole messages. It uses a file of its own and does not take the
`JSONFilePersistence` that this package exports, which stores what `RuntimePersistence` saves.

`HandoffClient`, `WorkflowClient` and `NegotiationRoomClient` contact no server. They keep their
state in memory until they are discarded.

## LLM Client

The SDK includes a provider-agnostic LLM client abstraction. Agents can query
language models through a unified interface without coupling to a specific vendor.

### Factory

The `createLlmClient` factory selects a provider based on explicit options or
environment variables. When nothing is specified it warns once and uses the mock client,
so tests never hit a real API.

```ts
import { createLlmClient } from '@sw4rm/js-sdk';

// Auto-detect from LLM_CLIENT_TYPE env var (default: "mock")
const client = createLlmClient();

// Explicit provider
const groq = createLlmClient({ clientType: 'groq' });
const claude = createLlmClient({
  clientType: 'anthropic',
  model: 'claude-sonnet-5-6',
});

// Override API key and timeout
const custom = createLlmClient({
  clientType: 'groq',
  apiKey: 'gsk_...',
  timeoutMs: 60_000,
});
```

### Credential resolution

Each provider resolves its API key in this order:

1. `apiKey` constructor / factory parameter
2. Environment variable (`GROQ_API_KEY` or `ANTHROPIC_API_KEY`)
3. Dotfile in the home directory (`~/.groq` or `~/.anthropic`, plain text, first line)

If none of these are set the constructor throws `LlmAuthenticationError`.

### Basic query

```ts
import { createLlmClient } from '@sw4rm/js-sdk';

const client = createLlmClient({ clientType: 'groq' });

const response = await client.query(
  'Analyze this task and suggest next steps.',
  {
    systemPrompt: 'You are a helpful task-analysis agent.',
    maxTokens: 2048,
    temperature: 0.7,
  },
);

console.log(response.content);       // generated text
console.log(response.model);         // e.g. "openai/gpt-oss-120b"
console.log(response.usage);         // { input_tokens, output_tokens }
```

An answer that uses all of `maxTokens` without any text is an `LlmError`, also while
streaming. An answer that was cut after some text is returned as it is.

### Streaming

`streamQuery` returns an `AsyncGenerator<string>` that yields text chunks as
they arrive over SSE.

```ts
import { createLlmClient } from '@sw4rm/js-sdk';

const client = createLlmClient({ clientType: 'anthropic' });

for await (const chunk of client.streamQuery('Write a status report.', {
  systemPrompt: 'You are a concise technical writer.',
})) {
  process.stdout.write(chunk);
}
```

### Mock client for testing

`MockLlmClient` never makes network calls. It records every query so tests
can assert on prompts, token counts, and call order.

```ts
import { MockLlmClient } from '@sw4rm/js-sdk';

const mock = new MockLlmClient({
  responses: ['First canned answer', 'Second canned answer'],
});

const r1 = await mock.query('Hello');
console.log(r1.content);     // "First canned answer"
console.log(mock.callCount); // 1

// Custom generator
const mock2 = new MockLlmClient({
  responseGenerator: (prompt) => `Echo: ${prompt}`,
});
```

### Rate limiting

All LLM clients share a process-wide token-bucket rate limiter. It is enabled
by default and adapts automatically:

- On **HTTP 429** the budget is reduced by a configurable factor (default 0.7x).
- After a cooldown period and enough consecutive successes the budget recovers.
- Callers block in `acquire()` until tokens are available; a timeout prevents
  indefinite waits.

No application code is needed -- rate limiting is built into every `query` and
`streamQuery` call.

### Error hierarchy

All LLM errors extend `LlmError`:

| Class | Trigger |
|---|---|
| `LlmAuthenticationError` | Invalid / missing API key, billing errors |
| `LlmRateLimitError` | HTTP 429 from the provider |
| `LlmTimeoutError` | Request exceeded timeout |
| `LlmContextLengthError` | Prompt exceeds model context window |

```ts
import { LlmRateLimitError, createLlmClient } from '@sw4rm/js-sdk';

const client = createLlmClient();

try {
  await client.query('...');
} catch (err) {
  if (err instanceof LlmRateLimitError) {
    // The rate limiter already reduced its budget; retry after a delay
  }
}
```

### Environment variables

| Variable | Default | Description |
|---|---|---|
| `LLM_CLIENT_TYPE` | `mock` | Provider for the factory: `groq`, `anthropic`, or `mock` |
| `LLM_DEFAULT_MODEL` | per-provider | Override the default model for any provider |
| `GROQ_API_KEY` | -- | Groq API key |
| `GROQ_DEFAULT_MODEL` | `openai/gpt-oss-120b` | Default model for the Groq client |
| `ANTHROPIC_API_KEY` | -- | Anthropic API key |
| `ANTHROPIC_DEFAULT_MODEL` | `claude-sonnet-5-6` | Default model for the Anthropic client |
| `LLM_RATE_LIMIT_ENABLED` | `1` | Set to `0` to disable the rate limiter |
| `LLM_RATE_LIMIT_TOKENS_PER_MIN` | `250000` | Token budget per minute |
| `LLM_RATE_LIMIT_ADAPTIVE` | `1` | Enable adaptive throttling on 429 |
| `LLM_RATE_LIMIT_REDUCTION_FACTOR` | `0.7` | Budget multiplier after a 429 |
| `LLM_RATE_LIMIT_RECOVERY_FACTOR` | `1.1` | Budget multiplier during recovery |
| `LLM_RATE_LIMIT_COOLDOWN_SECONDS` | `30` | Seconds to wait before recovery begins |
| `LLM_RATE_LIMIT_RECOVERY_SUCCESS_THRESHOLD` | `20` | Consecutive successes needed for recovery |

## Spec compliance

- Envelope, ACK lifecycle, Scheduler (priority/Duration), Worktree, HITL, Negotiation, Reasoning, Connector, Logging clients implemented.
- Streaming resilience and interceptor hooks included by default.
- JSON persistence for ActivityBuffer and ACK states.

## Operational Contracts

For production deployments, see the **[Operational Contracts](https://github.com/rahulrajaram/sw4rm/blob/npm-v0.7.0/sdks/docs/OPERATIONAL_CONTRACTS.md)** documentation, which defines:

- Connection timeouts and keep-alive settings
- Retry policies and error handling
- Data consistency guarantees
- Idempotency contracts
- State persistence guarantees

These are protocol-level contracts that all SW4RM SDKs honor.

## Links

- [Top-level README](https://github.com/rahulrajaram/sw4rm/blob/npm-v0.7.0/README.md)
- [Operational Contracts](https://github.com/rahulrajaram/sw4rm/blob/npm-v0.7.0/sdks/docs/OPERATIONAL_CONTRACTS.md)
- [Python SDK](https://github.com/rahulrajaram/sw4rm/blob/npm-v0.7.0/sdks/py_sdk/README.md)
- [Rust SDK](https://github.com/rahulrajaram/sw4rm/blob/npm-v0.7.0/sdks/rust_sdk/README.md)
