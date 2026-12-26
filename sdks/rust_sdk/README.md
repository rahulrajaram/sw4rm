# SW4RM Rust SDK

Reference Rust SDK for the SW4RM Agentic Protocol. This is one of five SDKs in this repository (Python, Rust, JavaScript, Elixir, Common Lisp) and provides high-performance gRPC clients and runtime utilities for building distributed autonomous agents.

## Complete wire interface (0.7.0 development target)

Every canonical RPC is available through the public generated clients under
`sw4rm_sdk::proto::sw4rm`. They cover 15 services and 57 RPCs with typed Prost
messages. Local handoff, workflow and negotiation-room helpers remain separate.
`Envelope::from(&EnvelopeData)` preserves the parent correlation and timestamp.

See the [SDK parity contract](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/sdk-parity.md) for message
representations, portable idempotency, local-only helpers and verification.


## Features

- **Type-safe gRPC clients** for all SW4RM protocol services
- **Async/await runtime** built on Tokio for high concurrency
- **Cooperative preemption** support for graceful agent shutdown
- **Envelope helpers** for message construction and parsing
- **Built-in logging and tracing** via tracing crate
- **Configurable endpoints** with sensible defaults
- Typed transport errors and explicit resource management
- **CONTROL helpers** and content-types for CONTROL-only flows (scheduler command v1, agent report v1)
- **LLM client abstraction** with Groq, Anthropic, and mock backends (feature `llm`)

## Install

```toml
[dependencies]
sw4rm-sdk = "0.7.0"
async-trait = "0.1"
serde_json = "1"
tokio = { version = "1", features = ["full"] }
```

The crate needs Rust 1.89 or newer and no protobuf compiler. It is tested on Linux x86-64.
To try a version that is not on crates.io yet, use the repository:
`sw4rm-sdk = { git = "https://github.com/rahulrajaram/sw4rm" }`.

## Running services

The SDK contains no servers. An agent of `AgentRuntime` needs a Router, a Registry and a
Scheduler, and `run` returns an error if one of them does not answer. In a checkout of the
repository, this starts all three on the default ports; Ctrl+C stops them:

```bash
cd sdks/rust_sdk/reference-services
./start_services.sh --local
```

The [Rust reference services](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/rust_sdk/reference-services/README.md) keep everything
in memory; the [Python ones](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/py_sdk/reference-services/README.md) store messages
on disk. The repository has no server for the Tool, HITL, Worktree, Connector, Negotiation,
Reasoning, Logging and Activity clients: those are for services that you provide.

Addresses are `host:port` or `http://host:port`. The SDK connects without TLS and refuses
`https://`; use a local TLS proxy if the connection leaves the machine.

### Basic agent

<!-- first-example -->
```rust,no_run
use async_trait::async_trait;
use sw4rm_sdk::*;

struct EchoAgent {
    config: AgentConfig,
    preemption: PreemptionManager,
}

#[async_trait]
impl Agent for EchoAgent {
    async fn on_message(&mut self, envelope: EnvelopeData) -> Result<()> {
        // Every agent gets every message. By convention the payload says whom it is for.
        let Ok(payload) = envelope.json_payload::<serde_json::Value>() else {
            return Ok(());
        };
        if payload["to"] != self.config.agent_id {
            return Ok(());
        }
        println!("Echo: {}", payload["text"]);
        Ok(())
    }

    fn config(&self) -> &AgentConfig {
        &self.config
    }

    fn preemption_manager(&self) -> &PreemptionManager {
        &self.preemption
    }
}

#[tokio::main]
async fn main() -> Result<()> {
    let config = AgentConfig::new("echo-1".to_string(), "Echo Agent".to_string());
    let agent = EchoAgent {
        config: config.clone(),
        preemption: PreemptionManager::new(),
    };
    AgentRuntime::new(config).run(agent).await
}
```

Send it a JSON message such as
`{"to": "echo-1", "text": "hello"}`. The program under
[Send a message](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/rust_sdk/EXAMPLES.md#send-a-message)
does that.

### What the runtime does

- `Ok` from a handler sends a FULFILLED ACK to the producer and releases the message at
  the router. An error sends a FAILED ACK; the router delivers the message again later.
  `Error::Validation`, `Error::InvalidEnvelope`, `Error::Serialization` and message types
  without a handler are REJECTED and not delivered again.
- A message whose payload names another agent in `to` is released without such an ACK.
- A repeated message (the same message ID, or the same producer and idempotency token) that
  was finished in the last hour is answered with the recorded result. The handler does not
  run again. After a crash a handler can run twice, so give effects outside the agent their
  own protection.
- Ctrl+C, SIGTERM and a preemption request stop the agent: the handler gets 8 seconds to
  finish, then `on_shutdown` runs, the agent deregisters and `run` returns `Ok`.
- To request preemption, send a CONTROL message with content type `application/json` and
  this payload. `reason` is optional. Without `to`, every agent that gets the message stops.

  ```json
  {"type": "PREEMPT_REQUEST", "to": "echo-1", "reason": "maintenance"}
  ```

- `run` returns an error when the message stream ends, or when a handler panics. Restart
  the agent then, for example with a supervisor.
- Messages are handled one at a time. A connection that has silently died is noticed after
  about 5.5 minutes.

### The activity file

The runtime records messages in `sw4rm_activity_rust.json` in the working directory, with a
journal and a `.lock` file beside it. One process at a time can use the file, so start each
agent in its own directory. The files can contain message data. New ones are readable only
by their owner; an activity file that exists keeps its permissions. A damaged file is an
error and stays in place.

## Architecture

The SDK is organized into several key modules:

- **`clients/`** - Type-safe gRPC clients for each service
- **`runtime/`** - Agent runtime and preemption management
- **`envelope/`** - Message envelope builders and utilities
- **`config/`** - Configuration structures and defaults
- **`types/`** - Common types and utilities
- **`error/`** - Error types and result handling
- **`llm/`** - Provider-agnostic LLM client (feature-gated)

## Protocol Services

The SDK provides clients for all SW4RM protocol services:

- **Registry** - Agent registration and discovery
- **Router** - Message routing and delivery, including sequence-based consumer ACKs
- **Scheduler** - Task scheduling and preemption
- **HITL** - Human-in-the-loop decisions
- **Worktree** - Code repository management
- **Tool** - Tool execution and management
- **Connector** - Tool provider registration
- **Negotiation** - Multi-agent negotiation
- **Reasoning** - Parallelism and debate evaluation
- **Logging** - Distributed logging and telemetry

### Router delivery acknowledgements

`stream_incoming` remains available for consumers that only need decoded
envelopes. Consumers participating in the router's at-least-once contract
should use `stream_incoming_with_seq`, process the returned envelope, then
call `ack_delivery(agent_id, seq, message_id, false)`. Use
`ack_permanent_failure` only when a message can never be processed; an acknowledgement
whose `recorded` field is false refers to a row that was already acknowledged
or expired.

The Rust SDK's vote aggregation helpers are compatible with the Python
confidence-weighted aggregation contract. `quorum::evaluate` provides the
same pure quorum policy evaluation, including distinct requested-critic
counting, ceiling-based fractions, and fail-closed, abstain, or available
failure actions. The default policy requires at least half of the requested
critics (`ceil(expected * 0.5)`) and escalates when that threshold is not met.

## Configuration

Configure service endpoints via the `Endpoints` struct:

```rust
use sw4rm_sdk::*;

let endpoints = Endpoints {
    registry: "http://localhost:50052".to_string(),
    router: "http://localhost:50051".to_string(),
    ..Default::default()
};

let config = AgentConfig::new("my-agent".to_string(), "My Agent".to_string())
    .with_endpoints(endpoints);
```

The SDK does not read `SW4RM_ROUTER_ADDR` or `SW4RM_REGISTRY_ADDR`. Read them in your
program if you want to use them. `AgentConfig::retry_attempts` has no effect: the SDK never
retries a call by itself.

### Deadlines and errors

- A unary call ends with `Error::Timeout` after 30 seconds. `with_timeout` of each client and
  `AgentConfig::timeout_ms` change that. `HitlClient::decide` has no limit by default, because
  a person may need long; a timeout is never an approval. Message streams have no deadline.
- A refusal by a service is an error with the reason. `RouterClient::send_message` returns
  it in `SendResult`: check `accepted`. Accepted means queued, not received; the consumer's
  ACK reports the rest.
- An envelope can have at most 4 MiB, the gRPC default. A larger one gives
  `Error::OversizePayload` before anything is sent.
- `ExecutionPolicyConfig::default()` asks for no network, minimal privileges and no retries.
  A tool call without a policy asks for nothing. Either way the tool service decides.

## Links

- [Overview](https://github.com/rahulrajaram/sw4rm/blob/master/README.md) and [documentation](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/index.md)
- [Quickstart](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/quickstart/index.md)
- [Release status and upgrade notes](https://github.com/rahulrajaram/sw4rm/blob/master/documentation/release-status.md)

## Examples

[EXAMPLES.md](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/rust_sdk/EXAMPLES.md) has a short sample per client. The
[examples directory](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/rust_sdk/examples/README.md) has programs that run without
services, for example `cargo run --example workflow` in a checkout.

### Example: CONTROL scheduler command

```rust
use sw4rm_sdk::{EnvelopeBuilder, constants, control::{SchedulerCommandV1, SchedulerStage, CT_SCHEDULER_COMMAND_V1}};

let cmd = SchedulerCommandV1::new(SchedulerStage::Run)
    .with_input(serde_json::json!({"repo":"demo"}));
let payload = cmd.to_bytes().unwrap();

let env = EnvelopeBuilder::new("frontend-agent".into(), constants::message_type::CONTROL)
    .with_payload(payload)
    .with_content_type(CT_SCHEDULER_COMMAND_V1.to_string())
    .build();
// send `env` via Router client
```

## LLM Client

The SDK includes a provider-agnostic LLM client behind the `llm` feature flag.
Supported backends: **Groq** (OpenAI-compatible), **Anthropic** (Claude), and a
**Mock** client for testing.

### Enable the feature

```toml
[dependencies]
sw4rm-sdk = { version = "0.7.0", features = ["llm"] }
tokio = { version = "1.0", features = ["full"] }
```

### Create a client with the factory

`create_llm_client` resolves the provider from its arguments, the
`LLM_CLIENT_TYPE` environment variable. Without either it logs a warning once and
uses the mock client, which calls no model and only repeats your prompt:

```rust,no_run
use sw4rm_sdk::llm::{create_llm_client, LlmClient};

// Detect provider from LLM_CLIENT_TYPE env var (defaults to "mock")
let client = create_llm_client(None, None).unwrap();

// Explicit provider
let client = create_llm_client(Some("groq"), None).unwrap();

// Explicit provider + model override
let client = create_llm_client(Some("anthropic"), Some("claude-opus-5-6")).unwrap();
```

### Query example (async)

```rust,no_run
use sw4rm_sdk::llm::{
    create_llm_client, LlmClient, LlmResponse,
};

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let client = create_llm_client(Some("groq"), None)?;

    let response: LlmResponse = client.query(
        "Summarize the latest build results.",
        Some("You are a concise CI assistant."),
        16_000,   // a thinking model counts its thoughts too
        f64::NAN, // sends no temperature; current Claude models refuse any value
        None,   // model_override (use provider default)
    ).await?;

    println!("Model: {}", response.model);
    println!("Reply: {}", response.content);
    println!("Tokens: {:?}", response.usage);
    Ok(())
}
```

### Credential resolution

Each provider resolves its API key using the same three-step chain:

| Priority | Source | Groq | Anthropic |
|----------|--------|------|-----------|
| 1 | Constructor `api_key` param | `GroqClient::new(Some("sk-..."), ...)` | `AnthropicClient::new(Some("sk-..."), ...)` |
| 2 | Environment variable | `GROQ_API_KEY` | `ANTHROPIC_API_KEY` |
| 3 | Dotfile in home directory | `~/.groq` | `~/.anthropic` |

If none of the three sources yields a key, the client returns
`LlmError::Authentication` at construction time.

### Errors and redirects

- An answer that uses all of `max_tokens` without any text is an error, and so is a
  stream that ends before the provider said that it is complete.
- The clients never follow a redirect: a 3xx answer is an error.
- `Debug` output of the clients and of `SecretValue` never shows the key.

### Rate limiting

Rate limiting is automatic and process-global. The Groq and Anthropic clients share a
single token-bucket that refills at 250,000 tokens per minute (Groq free-tier default).
When a provider returns HTTP 429 the bucket adaptively reduces its budget; after
a cooldown period and enough consecutive successes it recovers toward the
original baseline.

No application code is required -- the rate limiter runs transparently inside
every `query` and `stream_query` call of these clients. A request that is larger than
the whole budget is refused at once with `LlmError::RateLimit`.

### Environment variables

| Variable | Default | Description |
|----------|---------|-------------|
| `LLM_CLIENT_TYPE` | `"mock"` | Provider for `create_llm_client`: `"groq"`, `"anthropic"`, `"mock"` |
| `LLM_DEFAULT_MODEL` | (provider default) | Override default model for any provider |
| `GROQ_API_KEY` | -- | Groq API key |
| `GROQ_DEFAULT_MODEL` | `openai/gpt-oss-120b` | Groq default model |
| `ANTHROPIC_API_KEY` | -- | Anthropic API key |
| `ANTHROPIC_DEFAULT_MODEL` | `claude-sonnet-5-6` | Anthropic default model |
| `LLM_RATE_LIMIT_ENABLED` | `"1"` | Enable/disable the global rate limiter |
| `LLM_RATE_LIMIT_TOKENS_PER_MIN` | `250000` | Token budget per minute |
| `LLM_RATE_LIMIT_ADAPTIVE` | `"1"` | Enable adaptive throttle (reduce on 429, recover on success) |

### Mock client for tests

The mock client needs no API key and no feature flag:

```rust
use sw4rm_sdk::llm::{MockLlmClient, LlmClient};

# async fn run() -> Result<(), Box<dyn std::error::Error>> {
let client = MockLlmClient::new(
    "test-model".to_string(),
    vec!["First response".to_string(), "Second response".to_string()],
);

let r1 = client.query("a", None, 4096, f64::NAN, None).await?;
let r2 = client.query("b", None, 4096, f64::NAN, None).await?;
assert_eq!(r1.content, "First response");
assert_eq!(r2.content, "Second response");
assert_eq!(client.call_count(), 2);
# Ok(())
# }
```

## Testing

In a checkout of the repository, run `cargo test` and `cargo test --features llm` in
`sdks/rust_sdk`. The tests start what they need.

## Contributing

This SDK follows the SW4RM protocol specification. When contributing:

1. Ensure protobuf compatibility
2. Maintain async/await patterns
3. Add comprehensive error handling
4. Include tests for new features
5. Update documentation

## License

Apache-2.0. See [LICENSE](LICENSE).
