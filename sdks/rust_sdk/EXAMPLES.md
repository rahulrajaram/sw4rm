# SW4RM Rust SDK Examples

Short samples, one per task. The project's tests compile them. They need these dependencies:

```toml
[dependencies]
sw4rm-sdk = "0.7.0"
async-trait = "0.1"
futures = "0.3"
serde_json = "1"
tokio = { version = "1", features = ["full"] }
```

- [Register an agent](#register-an-agent)
- [Send a message](#send-a-message)
- [Receive messages](#receive-messages)
- [Handle messages that fail](#handle-messages-that-fail)
- [Wait for the ACK of a message](#wait-for-the-ack-of-a-message)
- [Submit a task](#submit-a-task)
- [Call a tool](#call-a-tool)
- [Ask a human](#ask-a-human)
- [Bind a worktree](#bind-a-worktree)
- [Review an artifact](#review-an-artifact)
- [Negotiate](#negotiate)
- [Send a log event](#send-a-log-event)
- [Trace calls](#trace-calls)

The repository has a Router, a Registry, a Scheduler and a coordination server. The samples
for a tool, a human, a worktree, a negotiation and a log event need a service of your own.

## Register an agent

`AgentRuntime` does this by itself. Without it, send a heartbeat regularly. `ok` is false
when the registry does not know the agent, for example after a restart of the registry.

```rust,no_run
use std::time::Duration;
use sw4rm_sdk::proto::sw4rm::common::AgentState;
use sw4rm_sdk::types::AgentDescriptor;
use sw4rm_sdk::{RegistryClient, Result};

#[tokio::main]
async fn main() -> Result<()> {
    let mut registry = RegistryClient::new("localhost:50052").await?;
    let agent = AgentDescriptor::new("analytics-1".to_string(), "Analytics".to_string())
        .with_description("Summarizes data".to_string())
        .with_capabilities(vec!["data-analysis".to_string()]);
    registry.register(&agent).await?;
    loop {
        tokio::time::sleep(Duration::from_secs(30)).await;
        let answer = registry
            .heartbeat(&agent.agent_id, AgentState::Running, None)
            .await?;
        if !answer.ok {
            registry.register(&agent).await?;
        }
    }
}
```

## Send a message

An envelope has no receiver: every agent that is known to the router gets it. The payload
says whom it is for. `accepted` means that the router queued the message.

```rust,no_run
use sw4rm_sdk::{constants, EnvelopeBuilder, Result, RouterClient};

#[tokio::main]
async fn main() -> Result<()> {
    let mut router = RouterClient::new("localhost:50051").await?;
    let envelope = EnvelopeBuilder::new("sender-1".to_string(), constants::message_type::DATA)
        .with_json_payload(&serde_json::json!({"to": "echo-1", "text": "hello"}))?
        .build();
    let result = router.send_message(&envelope).await?;
    println!("accepted: {}, {}", result.accepted, result.reason);
    Ok(())
}
```

## Receive messages

`AgentRuntime` is the simpler way; see the README. This is what it does at the router: a
message comes again until it is acknowledged with its `seq`.

```rust,no_run
use futures::StreamExt;
use sw4rm_sdk::{Result, RouterClient};

#[tokio::main]
async fn main() -> Result<()> {
    let mut router = RouterClient::new("localhost:50051").await?;
    let mut messages = router.stream_incoming_with_seq("reader-1").await?;
    while let Some(message) = messages.next().await {
        let message = message?;
        println!("{}", message.envelope.message_id);
        router.ack_delivered("reader-1", message.seq).await?;
    }
    eprintln!("The router ended the stream");
    Ok(())
}
```

## Handle messages that fail

Acknowledge a message only after its work is done. A message that you do not acknowledge
comes again when its lease ends, with the same `seq`, so leave it alone when a retry may
succeed. Discard it only when it can never be processed.

A message can also come again after its work was done, for example after a crash. Check its
idempotency token, or another key that you store, before an effect.

```rust,no_run
use futures::StreamExt;
use sw4rm_sdk::envelope::EnvelopeData;
use sw4rm_sdk::{Error, Result, RouterClient};

async fn process(message: &EnvelopeData) -> Result<()> {
    println!("{} from {}", message.message_id, message.producer_id);
    Ok(())
}

#[tokio::main]
async fn main() -> Result<()> {
    let mut router = RouterClient::new("localhost:50051").await?;
    let mut messages = router.stream_incoming_with_seq("reader-1").await?;
    while let Some(message) = messages.next().await {
        let message = message?;
        let id = &message.envelope.message_id;
        match process(&message.envelope).await {
            Ok(()) => {
                router.ack_delivered("reader-1", message.seq).await?;
            }
            Err(Error::InvalidEnvelope(reason)) => {
                router.ack_permanent_failure("reader-1", message.seq, id).await?;
                eprintln!("Dropped {id}: {reason}");
            }
            Err(error) => eprintln!("Will retry {id}: {error}"),
        }
    }
    Ok(())
}
```

## Wait for the ACK of a message

The manager records what was sent and which ACKs came back. Without a RECEIVED ACK in the
given number of seconds the message counts as `TIMED_OUT`. That does not mean that nobody
processed it.

```rust,no_run
use futures::StreamExt;
use sw4rm_sdk::ack_integration::AckLifecycleManager;
use sw4rm_sdk::activity_buffer::PersistentActivityBuffer;
use sw4rm_sdk::{constants, EnvelopeBuilder, Error, Result, RouterClient};

#[tokio::main]
async fn main() -> Result<()> {
    let mut router = RouterClient::new("localhost:50051").await?;
    let mut incoming = router.stream_incoming_with_seq("sender-1").await?;
    let records = PersistentActivityBuffer::new(1000, None)?;
    let id = "sender-1".to_string();
    let manager = AckLifecycleManager::new(router.clone(), records, id, true, 10);

    let envelope = EnvelopeBuilder::new("sender-1".to_string(), constants::message_type::DATA)
        .with_json_payload(&serde_json::json!({"to": "echo-1", "text": "hello"}))?
        .build();
    manager.send_message_with_ack(envelope).await?;

    while !manager.get_unacked_outgoing()?.is_empty() {
        let wait = tokio::time::timeout(std::time::Duration::from_secs(1), incoming.next());
        let message = match wait.await {
            Err(_) => continue, // nothing arrived within the second
            Ok(None) => return Err(Error::Connection("the stream has ended".to_string())),
            Ok(Some(message)) => message?,
        };
        if message.envelope.message_type == constants::message_type::ACKNOWLEDGEMENT {
            if let Some(record) = manager.process_incoming_ack(&message.envelope)? {
                println!("{}: stage {}", record.message_id, record.ack_stage);
            }
        }
        router.ack_delivered("sender-1", message.seq).await?;
    }
    Ok(())
}
```

## Submit a task

The priority goes from -19 (highest) to 20 (lowest). The reference scheduler records tasks;
it does not start them.

```rust,no_run
use sw4rm_sdk::{Result, SchedulerClient};

#[tokio::main]
async fn main() -> Result<()> {
    let mut scheduler = SchedulerClient::new("localhost:50053").await?;
    let params = br#"{"report": "daily"}"#.to_vec();
    scheduler
        .submit_task("task-1", "analytics-1", 0, params, "application/json", "")
        .await?;
    Ok(())
}
```

## Call a tool

The tool service receives the policy and has to enforce it. For `call_tool`, the policy's
timeout is also the deadline of the call. The client sets no deadline for a stream, as
below. The stream ends after the final frame. A stream that breaks off before it gives an
error. Allow retries only for a tool that can safely run twice.

```rust,no_run
use futures::StreamExt;
use std::time::Duration;
use sw4rm_sdk::clients::tool::ExecutionPolicyConfig;
use sw4rm_sdk::{Result, ToolClient};

#[tokio::main]
async fn main() -> Result<()> {
    let mut tools = ToolClient::new("localhost:50056").await?;
    let policy = ExecutionPolicyConfig {
        timeout: Some(Duration::from_secs(120)),
        max_retries: 3,
        backoff: "exponential".to_string(),
        budget_cpu_ms: 60_000,
        ..Default::default()
    };
    let args = br#"{"query": "SELECT 1"}"#.to_vec();
    let mut frames = tools
        .call_tool_stream("call-1", "query", "database", "application/json", args, Some(policy))
        .await?;
    while let Some(frame) = frames.next().await {
        match frame {
            Ok(frame) => println!("{} bytes", frame.data.len()),
            Err(error) => {
                eprintln!("The call failed: {error}");
                tools.cancel_tool("call-1").await?;
            }
        }
    }
    Ok(())
}
```

## Ask a human

`HitlClient::new` waits for the person without a limit. An error, a timeout included, is never an
approval. The service chooses the names of the actions.

```rust,no_run
use std::time::Duration;
use sw4rm_sdk::proto::sw4rm::common::HitlReasonType;
use sw4rm_sdk::{HitlClient, Result};

#[tokio::main]
async fn main() -> Result<()> {
    let hour = Duration::from_secs(3600);
    let mut hitl = HitlClient::with_timeout("localhost:50054", hour).await?;
    let context = br#"{"change": "delete old backups"}"#.to_vec();
    let actions = vec!["approve".to_string(), "reject".to_string()];
    let decision = hitl
        .decide(HitlReasonType::ManualOverride as i32, context, actions, 0)
        .await?;
    match decision.action.as_str() {
        "approve" => println!("Approved: {}", decision.rationale),
        other => println!("Not approved: {other:?}"),
    }
    Ok(())
}
```

## Bind a worktree

The service records the binding. It does not confine the agent to the directory.

```rust,no_run
use sw4rm_sdk::{Result, WorktreeClient};

#[tokio::main]
async fn main() -> Result<()> {
    let mut worktrees = WorktreeClient::new("localhost:50055").await?;
    worktrees.bind_worktree("agent-1", "repo-1", "feature-a").await?;
    println!("{:?}", worktrees.worktree_status("agent-1").await?);
    worktrees.unbind_worktree("agent-1", "feature-a").await?;
    Ok(())
}
```

## Review an artifact

`NegotiationRoomClient` works inside one process and needs no server. The coordinator
decides: nothing is approved by the votes alone.

```rust
use sw4rm_sdk::clients::negotiation_room::{
    ArtifactType, DecisionOutcome, NegotiationDecision, NegotiationProposal, NegotiationVote,
};
use sw4rm_sdk::voting::aggregate_votes;
use sw4rm_sdk::{NegotiationRoomClient, Result};

fn main() -> Result<()> {
    let room = NegotiationRoomClient::new();
    let text = |text: &str| text.to_string();
    let artifact = room.submit_proposal(NegotiationProposal::new(
        ArtifactType::Code,
        text("change-1"),
        text("author"),
        b"fn main() {}".to_vec(),
        text("text/x-rust"),
        vec![text("critic")],
        text("room-1"),
    ))?;
    let vote = NegotiationVote::new(
        artifact.clone(),
        text("critic"),
        8.5,
        0.9,
        true,
        vec![text("small")],
        vec![],
        vec![],
        text("room-1"),
    )?;
    room.submit_vote(vote)?;

    let votes = room.get_votes(&artifact)?;
    let score = aggregate_votes(&votes)?;
    let approved = votes.iter().all(|vote| vote.passed) && score.weighted_mean >= 7.0;
    let outcome = match approved {
        true => DecisionOutcome::Approved,
        false => DecisionOutcome::RevisionRequested,
    };
    room.store_decision(NegotiationDecision::new(
        artifact.clone(),
        outcome,
        votes,
        score,
        text("1"),
        text("All critics passed it"),
        text("room-1"),
    ))?;
    assert!(room.get_decision(&artifact)?.is_some());
    Ok(())
}
```

## Negotiate

The calls send proposals, evaluations and the decision to the negotiation service. They
return nothing: how the other participants learn of them depends on your service.

```rust,no_run
use std::time::Duration;
use sw4rm_sdk::proto::sw4rm::common::DebateIntensity;
use sw4rm_sdk::{NegotiationClient, Result};

#[tokio::main]
async fn main() -> Result<()> {
    let mut negotiation = NegotiationClient::new("localhost:50058").await?;
    let id = "allocation-1";
    let agents = vec!["finance".to_string(), "operations".to_string()];
    let limit = Some(Duration::from_secs(900));
    negotiation
        .open(id, "planning-1", "CPU hours", agents, DebateIntensity::High, limit)
        .await?;

    let json = "application/json";
    let shares = |training, services| {
        serde_json::to_vec(&serde_json::json!({"training": training, "services": services}))
    };
    negotiation.propose(id, "finance", json, shares(60, 40)?).await?;
    negotiation.counter(id, "operations", json, shares(40, 60)?).await?;
    negotiation.evaluate(id, "finance", 0.8, "Leaves enough for training").await?;
    negotiation.decide(id, "finance", json, shares(50, 50)?).await?;
    Ok(())
}
```

## Send a log event

```rust,no_run
use sw4rm_sdk::{LoggingClient, Result};

#[tokio::main]
async fn main() -> Result<()> {
    let mut logs = LoggingClient::new("localhost:50060").await?;
    logs.log("agent-1", "started", "INFO", r#"{"version": 1}"#, None).await?;
    Ok(())
}
```

## Trace calls

The SDK logs with the `tracing` crate; install a subscriber to see it. To send a correlation
ID in the header of every call, put a `MetadataInterceptor` on a generated client. The SDK
does not retry calls.

```rust,no_run
use sw4rm_sdk::interceptors::{create_intercepted_channel, MetadataInterceptor};
use sw4rm_sdk::proto::sw4rm::registry::registry_service_client::RegistryServiceClient;
use sw4rm_sdk::proto::sw4rm::registry::HeartbeatRequest;

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let channel = create_intercepted_channel("http://localhost:50052", None, false).await?;
    let headers = MetadataInterceptor::new(Some("batch-7".to_string()), "my-agent/1".to_string());
    let mut registry = RegistryServiceClient::with_interceptor(channel, headers);
    let request = HeartbeatRequest {
        agent_id: "analytics-1".to_string(),
        ..Default::default()
    };
    println!("known: {}", registry.heartbeat(request).await?.into_inner().ok);
    Ok(())
}
```
