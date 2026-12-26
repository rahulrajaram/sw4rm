# SW4RM Python SDK

> Development target: 0.7.0 (unpublished). PyPI currently provides 0.6.0.
> Read [migration and delivery limits](../../documentation/release-status.md).
> Server durability belongs to the separately run Python reference services;
> installing this SDK does not upgrade those services.


Reference Python SDK for the SW4RM Agentic Protocol. This is one of five SDKs in this repository (Python, Rust, JavaScript, Elixir, Common Lisp) and provides clients, a lightweight runtime, and helpers for ACK lifecycle, worktree/state handling, and more.

## Complete wire interface (0.7.0 development target)

`from sw4rm.clients import ProtocolClient` provides `call()` and `stream()` for
all 15 canonical services and 57 RPCs. Requests are generated `sw4rm.protos`
messages. The local `HandoffClient`, `WorkflowClient` and `NegotiationRoomClient`
keep their local behavior; use `ProtocolClient` for remote service calls.
A channel passed to the local `HandoffClient` now raises an error.

See the [SDK parity contract](../../documentation/sdk-parity.md) for message
representations, portable idempotency, local-only helpers and verification.


## Install

```bash
python -m pip install sw4rm-sdk
```

The SDK needs Python 3.9 or later. The package contains the generated protobuf
bindings. A checkout does not, so generate them before you install from one, in
this order and from the repository root:

```bash
make protos                         # creates venv/ and generates the bindings
python -m pip install .             # or, to change the SDK: pip install -e ".[dev]"
```

`pip install .` stops with an error if the bindings are missing.

The bindings register file names such as `common.proto` in one table for the
whole process. A program cannot import them next to another package that
registers a different file of the same name.

## Running services

SDKs connect to separately running services. The package contains no servers.
To try the samples, start the reference Router, Registry and Scheduler from a
checkout of the same version:

```bash
version=$(python -c "import sw4rm; print(sw4rm.__version__)")
git clone --branch "py-v$version" https://github.com/rahulrajaram/sw4rm
cd sw4rm/sdks/py_sdk/reference-services
bash start_services.sh --local
```

See the [reference service setup](reference-services/README.md) for the services
implemented in this repository, and the [SDK parity
examples](../../documentation/sdk-parity.md) for the complete wire interface. A
generated client does not imply that its server is implemented.

## Generate Protocol Stubs (dev)

If you plan to modify or regenerate protobuf stubs:

```bash
make protos
```

- Installs `grpcio-tools` through the `dev` extra
- Bindings for a release must be generated on Python 3.12 or earlier. Those made on
  3.13 or later need the newer `grpcio` and `protobuf` of that environment
- Generated files live under `sdks/py_sdk/sw4rm/protos`

## Quick Start

```python
import json
import grpc
from sw4rm.clients import RegistryClient, RouterClient
from sw4rm.exceptions import RPCError
from sw4rm.interceptors import channel_with_interceptors
from sw4rm.protos import common_pb2 as common

AGENT_ID = "my-agent"
router = RouterClient(channel_with_interceptors("localhost:50051"))
registry = RegistryClient(grpc.insecure_channel("localhost:50052"))


def handle(payload: dict) -> None:
    print("Working on", payload)


def consume() -> None:
    answer = registry.register({
        "agent_id": AGENT_ID,
        "name": "My Agent",
        "description": "Example agent",
        "capabilities": ["processing"],
        "communication_class": common.CommunicationClass.STANDARD,
    })
    if not answer.accepted:
        raise SystemExit(f"The registry refused the agent: {answer.reason}")
    for item in router.stream_incoming(AGENT_ID):
        message = item.msg
        try:
            payload = json.loads(message.payload)
            # Every agent gets every message. By convention "to" names the agent meant.
            if payload.get("to", AGENT_ID) == AGENT_ID:
                handle(payload)
        except Exception as error:
            # Not acknowledged, so the router delivers it again after its lease.
            print(f"{message.message_id} failed: {error!r}")
            continue
        router.ack_delivery(AGENT_ID, item.seq, message.message_id)


try:
    consume()
except KeyboardInterrupt:
    print("Stopped. Messages that were not acknowledged stay in the router.")
except RPCError as error:
    raise SystemExit(f"Lost the services: {error.details}. Start them, then this program.")
```

What to expect:

- `accepted` in the answer to `send_message` means that the router queued the
  message. `reason` says for how many agents. It does not mean that one has handled it.
- An unacknowledged message comes again after the lease, by default 30 seconds
  (`SW4RM_DELIVERY_LEASE_SECONDS` of the reference router). A handler that takes
  longer can therefore see its message twice, so make the work idempotent.
- A message that always fails comes back until you give it up with
  `ack_delivery(..., permanent_failure=True)`. The router then discards it.
- An agent ID is for one running process. A second stream with the same ID takes the
  messages of the first, which stays open without a sign.
- The program ends when it loses the router. Run it under a supervisor that
  restarts it, or call `consume()` again after a pause.
- A gRPC message holds at most 4 MiB, envelope included. A larger one raises
  `RPCError` with the error code `OVERSIZE_PAYLOAD`.

### Errors and deadlines

A failed call raises `sw4rm.exceptions.RPCError` with `status_code` and `details`.
The same error is a `grpc.RpcError`. Each call ends after 30 seconds unless you
create the client with another `timeout`, as in `RouterClient(channel, timeout=5)`.
It then raises `sw4rm.exceptions.TimeoutError`, which is an `RPCError` too. The
server may still have done the work. Streams have no deadline, except a tool stream
whose policy sets a time limit. Nor has `HitlClient`, which waits for a person,
unless you give it a `timeout`.

A connection can die without a sign. `channel_with_interceptors` therefore pings the
server every 310 seconds while a call is open. The call fails with `RPCError` if no
answer comes within 20 seconds. Pass `stream_keepalive_s` for another interval, but
by default gRPC servers close connections that ping more often than every 5 minutes.
A channel that you create with `grpc` has no such check unless you set its keepalive
options.

### TLS

A client uses the channel you give it. For a server with TLS, create a secure one:

```python
import grpc
from pathlib import Path
from sw4rm.clients import RouterClient


def secure_router(address: str, ca_file: str) -> RouterClient:
    """For a private CA. Without root_certificates, public CAs are trusted."""
    credentials = grpc.ssl_channel_credentials(root_certificates=Path(ca_file).read_bytes())
    return RouterClient(grpc.secure_channel(address, credentials))
```

The certificate must match the host in the address. For mutual TLS, also pass
`private_key` and `certificate_chain`. The reference servers do not offer TLS.

For an address that can be `https://`, for example from the environment or
`sw4rm.config`, use `channel_with_interceptors(address)`. It raises `ValueError` for
`https://` unless you pass `secure=True`. `grpc.insecure_channel` does not refuse
`https://`: the call usually fails because the name is unknown, but behind an HTTP proxy
(`http_proxy`, `grpc_proxy`) it can go out in clear text. We saw this with a test proxy
that accepts any name.

### Tracking a message until it is handled

`ACKLifecycleManager` records what you send and what became of it:

```python
import grpc
from sw4rm import constants as C
from sw4rm.ack_integration import ACKLifecycleManager
from sw4rm.activity_buffer import PersistentActivityBuffer
from sw4rm.clients import RouterClient
from sw4rm.envelope import build_envelope
from sw4rm.persistence import JSONFilePersistence

router = RouterClient(grpc.insecure_channel("localhost:50051"))
buffer = PersistentActivityBuffer(persistence=JSONFilePersistence("activity.json"))
manager = ACKLifecycleManager(router, buffer, "my-agent")

result = manager.send_message_with_ack(
    build_envelope(producer_id="my-agent", message_type=C.DATA, payload=b'{"to": "worker"}')
)
print(result.accepted, result.reason)

# Whatever a crash or a lost reply left open, and what nobody received in time.
for record in manager.reconcile_acks():
    print(record.message_id, record.ack_stage, record.ack_note)


def handle(envelope: dict) -> None:
    """Your code for other messages. If it raises, they are not acknowledged and come again."""
    print(envelope["payload"])


def read_acks() -> None:
    """The one loop of this agent that reads its stream."""
    for item in router.stream_incoming("my-agent"):
        fields = item.msg.DESCRIPTOR.fields
        envelope = {field.name: getattr(item.msg, field.name) for field in fields}
        if envelope["message_type"] == C.ACKNOWLEDGEMENT:
            manager.process_incoming_ack(envelope)  # None if it is not for a message of ours
        else:
            handle(envelope)
        router.ack_delivery("my-agent", item.seq, item.msg.message_id)
```

An accepted message is only sent. The receiver's ACKs come as messages on your
own stream, so also run `read_acks`, for example in a thread. Without `RECEIVED`
within 10 seconds, `reconcile_acks()` marks a message `TIMED_OUT`. Nothing calls it
for you.

To retry, send a new envelope with the same `idempotency_token` and `correlation_id`
and a higher `retry_count`. The receiver's `MessageProcessor` runs the handler once for a token
that was fulfilled or rejected. To reply, build an envelope with the request's
`correlation_id`.

### State files

Activity, policy, secret and worktree files are for one user and one process:

- New files are private to the user (mode 0600). Secrets are stored as plain text.
- A second process that opens an activity file gets `BlockingIOError`. Give each
  process its own file. On Windows nothing checks this.
- A damaged file raises an error and is not overwritten. If you choose
  `load_failure_mode="empty"`, it is kept next to the new one as `.damaged-*`.
- Move, copy or delete `activity.json` and `activity.json.journal` together.

## Client Reference

The Python SDK provides clients for all SW4RM protocol services:

### SchedulerClient

Manages task scheduling and agent execution lifecycle. The reference scheduler only
records these requests: it tells no agent about a task, a preemption or a shutdown,
and no call reports that a task finished. `ok` and `enqueued` mean recorded, not done.
To preempt a running agent, send it a CONTROL message with the content type
`application/json` and the payload
`{"type": "PREEMPT_REQUEST", "to": "worker-1", "reason": "..."}`, and pass that to
`Agent.on_control`. Then `safe_point()` returns True. Without `to`, every agent that
gets the message obeys it.

```python
from sw4rm.clients.scheduler import SchedulerClient
import grpc

channel = grpc.insecure_channel("localhost:50053")
scheduler = SchedulerClient(channel)

# Submit a task for scheduling
response = scheduler.submit_task(
    agent_id="worker-1",
    task_id="task-123",
    priority=5,  # -19 (most urgent) to 20 (least urgent)
    scope="global.resource",  # For conflict detection
    params=b'{"action": "process"}',
    content_type="application/json"
)
if not response.accepted:
    raise SystemExit(f"The scheduler refused the task: {response.reason}")

# Request preemption of a running task
scheduler.request_preemption(
    agent_id="worker-1",
    task_id="task-123",
    reason="Higher priority task arrived"
)

# Poll the activity buffer. An empty list does not mean that a task succeeded.
from datetime import timedelta
activities = scheduler.poll_activity_buffer(agent_id="worker-1")
for activity in activities.entries:
    print(f"Task {activity.task_id}: {activity.status}")

# Purge completed tasks from activity buffer
scheduler.purge_activity(
    agent_id="worker-1",
    task_ids=["task-123", "task-124"]
)

# Graceful agent shutdown
scheduler.shutdown_agent(
    agent_id="worker-1",
    grace_period=timedelta(seconds=30)
)
```

### ActivityClient

Persists and retrieves negotiation artifacts via ActivityService. This is separate from the local Activity Buffer used by agents and the Scheduler.

```python
from sw4rm.clients.activity import ActivityClient
from datetime import datetime, timezone
import grpc

channel = grpc.insecure_channel("localhost:PORT")  # Activity service address
activity = ActivityClient(channel)

# Append an artifact for a negotiation
created_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
response = activity.append_artifact(
    negotiation_id="neg-123",
    kind="contract",  # common kinds: contract, diff, decision, score, note
    version="v3",
    content_type="application/json",
    content=b'{"contract": "v3 data"}',
    created_at=created_at,
)
if not response.ok:
    raise RuntimeError(response.reason)

# List artifacts (optionally filter by kind)
artifacts = activity.list_artifacts(negotiation_id="neg-123", kind="contract")
for artifact in artifacts.items:
    print(f"{artifact.kind} {artifact.version} {artifact.content_type}")
```

### WorktreeClient

Manages worktree bindings and state transitions for agents that need file system access.

```python
from sw4rm.clients.worktree import WorktreeClient
import grpc

channel = grpc.insecure_channel("localhost:50055")  # Worktree service port
worktree = WorktreeClient(channel)

# Bind agent to a worktree (UNBOUND -> BOUND_HOME)
answer = worktree.bind(
    agent_id="dev-agent-1",
    repo_id="repo-main",
    worktree_id="wt-feature-123"
)
if not answer.ok:
    raise SystemExit(f"Refused: {answer.reason}")

# Check worktree status
status = worktree.status(agent_id="dev-agent-1")
print(f"State: {status.state}, Worktree: {status.worktree_id}")

# Request switch to different worktree (BOUND_HOME -> SWITCH_PENDING)
worktree.request_switch(
    agent_id="dev-agent-1",
    target_worktree_id="wt-hotfix-456",
    requires_hitl=True  # Human approval required
)

# Approve switch (HITL approval) (SWITCH_PENDING -> BOUND_NON_HOME)
worktree.approve_switch(
    agent_id="dev-agent-1",
    target_worktree_id="wt-hotfix-456",
    ttl_ms=300000  # 5 minute TTL
)

# Or reject switch (SWITCH_PENDING -> BOUND_HOME)
worktree.reject_switch(
    agent_id="dev-agent-1",
    reason="Security policy violation"
)

# Unbind when done (Any -> UNBOUND)
worktree.unbind(agent_id="dev-agent-1")
```

### ToolClient

Executes tool calls with unary and streaming support.

```python
from sw4rm.clients.tool import ToolClient
import grpc

channel = grpc.insecure_channel("localhost:50056")  # Tool service port
tool_client = ToolClient(channel)

# Execute a unary tool call
call_config = {
    "call_id": "call-001",
    "tool_name": "code_analyzer",
    "provider_id": "static-analyzer-v2",
    "args": b'{"file": "main.py"}',
    "content_type": "application/json",
    "policy": {
        "timeout": {"seconds": 5},
        "max_retries": 2,
        "worktree_required": True
    },
    "stream": False
}

result = tool_client.call(call_config)
print(f"Result: {result.data}")

# Execute a streaming tool call
call_config["stream"] = True
for frame in tool_client.call_stream(call_config):
    print(f"Frame {frame.frame_no}: {frame.data}")

# Cancel a running tool call
tool_client.cancel({"call_id": "call-001"})
```

The client uses `timeout` or `budget_wall_ms`, whichever is shorter, as the deadline
of the call. It passes the rest of the policy to the provider and sends each call
once: retry a failed call only if the tool is idempotent. A stream that ends
without a final frame raises `RPCError`, because its result is incomplete.

### HitlClient

`HitlClient(channel).decide(...)` waits for a person, without a limit. To set one, use
`HitlClient(channel, timeout=3600)`, in seconds. The answer's `action` is `approve`, `deny`, `modify` or
`defer`. Only `approve` is an approval. A timeout or an error never is.

### ConnectorClient

Registers tool providers and describes their tool capabilities.

```python
from sw4rm.clients.connector import ConnectorClient
import grpc

channel = grpc.insecure_channel("localhost:PORT")  # Connector service address
connector = ConnectorClient(channel)

# Register a tool provider and its tools
tools = [
    {
        "tool_name": "code_analyzer",
        "input_schema": "https://example.com/schemas/code_analyzer/input.json",
        "output_schema": "https://example.com/schemas/code_analyzer/output.json",
        "idempotent": True,
        "needs_worktree": True,
        "default_timeout_s": 30,
        "max_concurrency": 4,
        "side_effects": "filesystem",
    }
]
response = connector.register_provider(
    provider_id="static-analyzer-v2",
    tools=tools
)
if not response.ok:
    raise RuntimeError(response.reason)

# Fetch tool descriptors for a provider
described = connector.describe_tools(provider_id="static-analyzer-v2")
for tool in described.tools:
    print(tool.tool_name, tool.idempotent)
```

### LoggingClient

Ingests structured log events for audit trails and observability.

```python
from sw4rm.clients.logging import LoggingClient
from google.protobuf.timestamp_pb2 import Timestamp
from datetime import datetime, timezone
import grpc
import json

channel = grpc.insecure_channel("localhost:50060")  # Logging service port
logging_client = LoggingClient(channel)

ts = Timestamp()
ts.FromDatetime(datetime.now(timezone.utc))

event = {
    "ts": ts,
    "correlation_id": "corr-123",
    "agent_id": "agent-1",
    "event_type": "task_started",
    "level": "INFO",
    "details_json": json.dumps({
        "task_id": "task-1",
        "queue": "default"
    }),
}

response = logging_client.ingest(event)
if not response.ok:
    raise RuntimeError("Log ingest failed")
```

> **Tip:** For `RuntimeError: Protobuf stubs not generated`, see [Troubleshooting](#protobuf-stubs-not-generated).

### SchedulerPolicyClient

Manages negotiation policies, profiles, and evaluations.

```python
from sw4rm.clients.scheduler_policy import SchedulerPolicyClient
from sw4rm.protos import policy_pb2
import grpc

channel = grpc.insecure_channel("localhost:50053")
policy_client = SchedulerPolicyClient(channel)

# Set negotiation policy
policy_client.set_negotiation_policy(policy_pb2.NegotiationPolicy(
    max_rounds=5,
    score_threshold=0.75,
    diff_tolerance=0.15,
    round_timeout_ms=60000,
    token_budget_per_round=8000,
    oscillation_limit=3,
    hitl={"mode": "PauseOnFinalAccept"},
))

# Get current policy
current_policy = policy_client.get_negotiation_policy()

# Get effective policy for a negotiation
effective = policy_client.get_effective_policy(negotiation_id="neg-456")

# Submit evaluation report
report = policy_pb2.EvaluationReport(
    from_agent="agent-1",
    deterministic_score=0.85,  # 0 to 1
    llm_confidence=0.9,
    notes="Good progress, minor issues addressed",
)
policy_client.submit_evaluation(negotiation_id="neg-456", report=report)

# HITL action
policy_client.hitl_action(
    negotiation_id="neg-456",
    action="approve",
    rationale="Manual review completed, looks good"
)
```

### NegotiationClient

Manages multi-agent negotiation sessions for collaborative decision-making.

```python
from sw4rm.clients.negotiation import NegotiationClient
import grpc

channel = grpc.insecure_channel("localhost:50058")  # Negotiation service port
neg_client = NegotiationClient(channel)

# Open a negotiation session
neg_client.open(
    negotiation_id="neg-feature-design",
    correlation_id="workflow-789",
    topic="Feature API Design",
    participants=["architect-1", "security-agent", "reviewer-1"],
    intensity=2,  # MEDIUM debate intensity
    debate_timeout_seconds=300
)

# Submit initial proposal
neg_client.propose(
    negotiation_id="neg-feature-design",
    from_agent="architect-1",
    content_type="application/json",
    payload=b'{"endpoint": "/api/v2/users", "method": "POST"}'
)

# Submit counter-proposal
neg_client.counter(
    negotiation_id="neg-feature-design",
    from_agent="security-agent",
    content_type="application/json",
    payload=b'{"endpoint": "/api/v2/users", "method": "POST", "auth": "required"}'
)

# Evaluate proposal
neg_client.evaluate(
    negotiation_id="neg-feature-design",
    from_agent="reviewer-1",
    confidence_score=0.85,
    notes="Looks good with auth requirement"
)

# Make final decision
neg_client.decide(
    negotiation_id="neg-feature-design",
    decided_by="architect-1",
    content_type="application/json",
    result=b'{"endpoint": "/api/v2/users", "method": "POST", "auth": "required", "approved": true}'
)

# Abort if needed
neg_client.abort(
    negotiation_id="neg-feature-design",
    reason="Requirements changed"
)
```

## Agent Runtime

The SDK provides a state machine-based agent runtime for building robust agents.

```python
from sw4rm.runtime.agent import Agent, AgentState

class MyWorkerAgent(Agent):
    def on_state_change(self, old_state: int, new_state: int) -> None:
        print(f"State: {AgentState.name(old_state)} -> {AgentState.name(new_state)}")

    def on_scheduled(self, task_id: str) -> None:
        print(f"Scheduled for task: {task_id}")

    def on_preempt_request(self, reason: str) -> None:
        print(f"Preemption requested: {reason}")
        # Save state and prepare to yield

    def on_suspend(self) -> None:
        # Persist state before suspension
        print("Saving progress")

    def on_resume(self) -> None:
        # Restore state after resumption
        print("Loading progress")

# Create and initialize agent
agent = MyWorkerAgent("worker-1", "My Worker")
assert agent.state == AgentState.INITIALIZING

# Start the agent
agent.start()
assert agent.state == AgentState.RUNNABLE

# Simulate scheduler assigning a task
agent.schedule("task-001")
assert agent.state == AgentState.SCHEDULED

# Begin execution
agent.run()
assert agent.state == AgentState.RUNNING

# Do the work, and look between items whether to make room for something urgent
for item in ["first", "second"]:
    if agent.safe_point():
        agent.suspend()
        # ... later, when the scheduler lets the agent continue:
        agent.resume()
        agent.run()
    print("Working on", item)

# safe_point() stays False in here, even if a preemption is requested
with agent.non_preemptible(deadline_ms=5000):
    print("Writing the result")

# Wait for external input
agent.wait()
assert agent.state == AgentState.WAITING

# Resume after receiving input
agent.run()

# Complete the task
agent.complete()
assert agent.state == AgentState.COMPLETED

# After cleanup and reporting the result, take the next task
agent.ready()
assert agent.state == AgentState.RUNNABLE
```

### State Machine

The agent runtime implements a 12-state lifecycle state machine:

- INITIALIZING: Agent is being set up
- RUNNABLE: Ready to be scheduled
- SCHEDULED: Assigned a task
- RUNNING: Actively executing
- WAITING: Waiting for external input
- WAITING_RESOURCES: Waiting for resources
- SUSPENDED: Preempted/suspended
- RESUMED: Resuming from suspension
- COMPLETED: Finished its task; `ready()` makes it runnable again
- FAILED: Encountered a failure
- SHUTTING_DOWN: Shutting down
- RECOVERING: Recovering from failure

Any other transition raises `StateTransitionError`, which names the states that are
allowed, and changes nothing. See the [state
machine](../../documentation/architecture/state-machines.md) for the complete table.

An agent shuts down from `RUNNING` or `RECOVERING` only. In other states, just stop
your process. The SDK has no timers: call `fail()` if a state lasts too long.

## Advanced Features

### NegotiationRoomClient

Implements the producer-critic-coordinator pattern for multi-agent artifact approval.
By default this client keeps everything in the memory of one process. Agents in
different processes can share proposals and votes with the remote service through
`ProtocolClient`. That service has no call to store a decision, so send the decision
as a message.

```python
from sw4rm.clients import NegotiationRoomClient
from sw4rm.negotiation_coordinator import NegotiationCoordinator
from sw4rm.negotiation_types import (
    NegotiationDecision,
    NegotiationProposal,
    NegotiationVote,
    ArtifactType,
    DecisionOutcome,
    aggregate_votes,
)
from sw4rm.policy_types import NegotiationPolicy

client = NegotiationRoomClient()

# Producer submits an artifact for review
proposal = NegotiationProposal(
    artifact_type=ArtifactType.CODE,
    artifact_id="code-review-123",
    producer_id="developer-agent",
    artifact=b'def hello(): return "world"',
    artifact_content_type="text/x-python",
    requested_critics=["security-critic", "style-critic"],
    negotiation_room_id="room-1"
)
artifact_id = client.submit_proposal(proposal)

# Critics submit votes
for critic in proposal.requested_critics:
    client.submit_vote(NegotiationVote(
        artifact_id=artifact_id,
        critic_id=critic,
        score=8.5,  # 0 to 10
        passed=True,
        confidence=0.9,
        strengths=["Easy to read"],
        weaknesses=[],
        recommendations=["Add type hints"],
        negotiation_room_id="room-1",
    ))

# Coordinator decides. Nothing else does, so without this step the wait times out.
votes = client.get_votes(artifact_id)
scores = aggregate_votes(votes)
policy = NegotiationPolicy(score_threshold=0.8)
coordinator = NegotiationCoordinator()
outcome = coordinator.apply_policy(scores, policy)
client.store_decision(NegotiationDecision(
    artifact_id=artifact_id,
    outcome=outcome,
    votes=votes,
    aggregated_score=scores,
    policy_version="1",
    reason=coordinator.generate_decision_reason(outcome, scores, votes, policy),
    negotiation_room_id="room-1",
))

# Producer waits for the decision, or gets a TimeoutError
decision = client.wait_for_decision(artifact_id, timeout_s=30.0)
assert decision.outcome is DecisionOutcome.APPROVED
```

High scores are not enough for an approval: at least 80 % of the critics must pass
the artifact, and no vote may have a confidence below 0.3.

### Workflow Engine

DAG-based workflow orchestration for multi-agent pipelines.

> **Note:** `WorkflowClient` is also available via `from sw4rm.clients import WorkflowClient` for SDK parity with Rust/JS. It is an alias for `WorkflowEngine`.

```python
from sw4rm.workflow import WorkflowBuilder, WorkflowEngine, TriggerType
# Or: from sw4rm.clients import WorkflowClient  # Same as WorkflowEngine

# Build a workflow DAG
builder = WorkflowBuilder("data_pipeline")
builder.add_node("fetch", "fetcher-agent")
builder.add_node("validate", "validator-agent")
builder.add_node("process", "processor-agent")
builder.add_node("store", "storage-agent")

# Pass data on: every node reads and replaces "document" in the shared data
for node_id in ("fetch", "validate", "process", "store"):
    builder.set_input_mapping(node_id, {"text": "document"})
    builder.set_output_mapping(node_id, {"result": "document"})

# Define dependencies (creates DAG edges)
builder.add_dependency("fetch", "validate")
builder.add_dependency("validate", "process")
builder.add_dependency("process", "store")

# A trigger type is only a note. The engine runs a node when its dependencies are done.
builder.set_trigger("fetch", TriggerType.MANUAL)

# Build immutable workflow definition
workflow = builder.build()

# The executor does the work of a node
def my_executor(node, input_data: dict) -> dict:
    return {"result": f"{input_data['text']} > {node.node_id}"}

engine = WorkflowEngine(workflow, executor=my_executor)
final_state = engine.execute(initial_data={"document": "raw"})

# Check results
for node_id, node_state in final_state.node_states.items():
    print(f"{node_id}: {node_state.status.value} - {node_state.result}")
assert final_state.shared_data["document"] == "raw > fetch > validate > process > store"
```

Without an executor the engine only marks the nodes completed. No agent does
anything.

If a node fails, `execute()` raises its error. To be able to continue, keep the state
yourself: `resume_from_checkpoint(WorkflowState(workflow.workflow_id))` starts a
workflow, updates that state, and called again with it runs only what did not complete.

### Voting and Aggregation

Confidence-weighted voting strategies for negotiation decisions.

```python
from sw4rm.voting import (
    VotingAggregator,
    ConfidenceWeightedAggregator,
    SimpleAverageAggregator,
    MajorityVoteAggregator,
    BordaCountAggregator,
)
from sw4rm.negotiation_types import NegotiationVote

# Create votes from critics
votes = [
    NegotiationVote(
        artifact_id="art-1", critic_id="c1",
        score=8.0, passed=True, confidence=0.9,
        strengths=[], weaknesses=[], recommendations=[], negotiation_room_id="room-1",
    ),
    NegotiationVote(
        artifact_id="art-1", critic_id="c2",
        score=6.0, passed=True, confidence=0.7,
        strengths=[], weaknesses=[], recommendations=[], negotiation_room_id="room-1",
    ),
    NegotiationVote(
        artifact_id="art-1", critic_id="c3",
        score=9.0, passed=True, confidence=0.95,
        strengths=[], weaknesses=[], recommendations=[], negotiation_room_id="room-1",
    ),
]

# Use confidence-weighted aggregation (recommended)
aggregator = VotingAggregator(ConfidenceWeightedAggregator())
result = aggregator.aggregate(votes)
print(f"Weighted score: {result.weighted_mean:.2f}")

# Detect consensus or polarization
if aggregator.detect_polarization(votes):
    print("Critics strongly disagree - escalate to HITL")
elif aggregator.detect_consensus(votes, threshold=0.8):
    print("Strong consensus reached")

# Get comprehensive summary
summary = aggregator.get_vote_summary(votes)
print(f"Entropy: {summary['entropy']:.2f}")
```

### Policy Store

Versioned policy storage with immutable snapshots.

```python
from sw4rm.policy_store import InMemoryPolicyStore, JSONFilePolicyStore
from sw4rm.policy_types import EffectivePolicy, NegotiationPolicy

# Create a policy
policy = EffectivePolicy(
    policy_id="prod-standard",
    negotiation=NegotiationPolicy(
        max_rounds=5,
        score_threshold=0.75,
    )
)

# In-memory store (for testing)
store = InMemoryPolicyStore()
policy_id = store.save_policy(policy)

# Retrieve latest version
retrieved = store.get_policy(policy_id)

# Get version history
history = store.get_policy_history(policy_id)
for version in history:
    print(f"Version: {version.version}")

# Persistent JSON store
persistent_store = JSONFilePolicyStore("policies")
persistent_store.save_policy(policy)
```

### Handoff Protocol

Agent-to-agent task handoff with context preservation. This client keeps handoffs in
the memory of one process, so an agent in another process cannot see them. Use
`ProtocolClient` for the remote service.

```python
from sw4rm.clients import HandoffClient
from sw4rm.handoff import (
    HandoffRequest,
    HandoffContext,
    serialize_context,
)

client = HandoffClient()

# Create handoff context
context = HandoffContext(
    conversation_history=[
        {"role": "user", "content": "Analyze this code"},
        {"role": "assistant", "content": "I see a Python file..."},
    ],
    tool_state={"current_file": "main.py"},
    metadata={"task_type": "code_review"}
)

# Request handoff to specialist agent
request = HandoffRequest(
    from_agent="generalist-agent",
    to_agent="security-specialist",
    reason="Security analysis required",
    context_snapshot=serialize_context(context),
    capabilities_required=["security_analysis", "vulnerability_detection"],
    timeout=30,  # seconds to answer; after that the request is EXPIRED
)

response = client.request_handoff(request)
print(response.status)  # HandoffStatus.PENDING: nobody has accepted it yet

# The specialist looks for requests and answers
for pending in client.get_pending_handoffs("security-specialist"):
    print(pending.reason)
client.accept_handoff(response.handoff_id)

# The generalist learns the answer by asking
print(client.get_handoff_status(response.handoff_id).status)  # HandoffStatus.ACCEPTED
```

`to_agent` must name an agent. The helper does not choose one by capability.

### Content Types

Semantic content type registry for message validation.

```python
from sw4rm.content_types import (
    ContentTypeRegistry,
    SCHEDULER_SEED,
    SCHEDULER_COMMAND,
    AGENT_REPORT,
    NEGOTIATION_PROPOSAL,
)

registry = ContentTypeRegistry()

# Register schema for validation
seed_schema = {
    "type": "object",
    "properties": {"seed": {"type": "string"}},
    "required": ["seed"]
}
registry.register(SCHEDULER_SEED, seed_schema)

# Validate payloads
is_valid = registry.validate(SCHEDULER_SEED, b'{"seed": "task-123"}')

# Parse content type with version
base_type, params = registry.parse_content_type("application/vnd.sw4rm.scheduler.seed+json;v=1")
print(f"Version: {params.get('v')}")  # "1"
```

### Cross-Cutting Concerns

The SDK provides structured logging, distributed tracing, and feature flags.

```python
# Structured logging (correlation comes from tracing context)
from sw4rm.logging import get_logger
from sw4rm.tracing import create_trace, with_trace_context

logger = get_logger("my_agent", agent_id="agent-1")
trace = create_trace(metadata={"workflow_id": "wf-123"})
with with_trace_context(trace):
    logger.info("Processing task", task_id="t-456")

# Distributed tracing
from sw4rm.tracing import create_child_span

root = create_trace(metadata={"service": "my-agent"})
with with_trace_context(root):
    child = create_child_span(root, metadata={"operation": "process_message"})
    with with_trace_context(child):
        # ... do work ...
        pass

# Feature flags
from sw4rm.feature_flags import FeatureFlags

flags = FeatureFlags()
flags.set_flag("enable_caching", True)
flags.set_flag("max_retries", 3)

if flags.is_enabled("enable_caching"):
    # Use cache
    pass
```

## LLM Clients

The SDK includes a provider-agnostic LLM client layer so agents can call language
models without coupling to a specific vendor. All clients share a common async
interface (`LLMClient`) with `query()` and `stream_query()` methods.

### Installation

LLM dependencies are optional extras. Install only what you need:

```bash
# Groq only
pip install "sw4rm-sdk[groq]"

# Anthropic only
pip install "sw4rm-sdk[anthropic]"

# Both providers
pip install "sw4rm-sdk[llm]"
```

The mock client requires no extra dependencies and is always available.

### Creating a Client

Use the factory function to create clients:

```python
from sw4rm.llm import create_llm_client

# Explicit provider
client = create_llm_client(client_type="groq")
client = create_llm_client(client_type="anthropic")
client = create_llm_client(client_type="mock")

# Auto-detect from LLM_CLIENT_TYPE env var (defaults to "mock")
client = create_llm_client()
```

### Credential Resolution

Each provider resolves credentials in the same order:

1. `api_key` constructor parameter
2. Environment variable (`GROQ_API_KEY` or `ANTHROPIC_API_KEY`)
3. Dotfile in home directory (`~/.groq` or `~/.anthropic`, plain text, one line)

If no credential is found, the client raises `LLMAuthenticationError` at
construction time.

The clients refuse redirects, so the key and prompt go only to the provider.
`timeout` limits a whole `query()`, retries included. `max_tokens` counts
thinking too and is 16000 by default. `temperature` is sent only if you set it,
because current Claude models refuse it.

### Basic Query

All clients are async. `query()` returns an `LLMResponse` dataclass with
`content`, `model`, and `usage` fields:

```python
import asyncio
from sw4rm.llm import create_llm_client

async def main():
    client = create_llm_client(client_type="groq")

    response = await client.query(
        "Summarize the status of task T-100.",
        system_prompt="You are a concise project status reporter.",
        max_tokens=256,
        temperature=0.3,
    )
    print(response.content)
    print(response.usage)  # {"input_tokens": ..., "output_tokens": ...}

asyncio.run(main())
```

### Streaming

`stream_query()` yields text chunks as they arrive:

```python
async def stream_example():
    client = create_llm_client(client_type="anthropic")

    async for chunk in client.stream_query(
        "Generate a detailed report.",
        system_prompt="You are a report writer.",
    ):
        print(chunk, end="", flush=True)
```

### Rate Limiting

A global token-bucket rate limiter is shared by all clients in the process.
It is enabled by default and adapts automatically:

- On a 429 response, the token budget is reduced (default factor: 0.7x).
- After enough successful requests and a cooldown period, the budget recovers
  (default factor: 1.1x).

No code changes are required -- rate limiting is transparent to callers.

### Mock Client for Testing

The `MockLLMClient` is useful in tests. It supports canned responses, cycling
response lists, and custom generator functions:

```python
from sw4rm.llm import MockLLMClient

# Default: echoes the prompt
client = MockLLMClient()

# Cycle through fixed responses
client = MockLLMClient(responses=["Yes", "No", "Maybe"])

# Custom generator
client = MockLLMClient(response_generator=lambda p: p.upper())

# Inspect call history after test
assert client.call_count == 0
```

### Environment Variables

| Variable | Default | Description |
|---|---|---|
| `LLM_CLIENT_TYPE` | `mock` | Provider for `create_llm_client()` when no explicit type is given. `mock` returns canned text; using it without choosing it logs a warning |
| `LLM_DEFAULT_MODEL` | -- | Default model for the client that `create_llm_client()` makes. Unset, each client uses its own default |
| `GROQ_API_KEY` | -- | Groq API key |
| `GROQ_DEFAULT_MODEL` | `openai/gpt-oss-120b` | Default model for the Groq client |
| `ANTHROPIC_API_KEY` | -- | Anthropic API key |
| `GROQ_BASE_URL` | provider's address | Another address for the Groq API, such as a test server |
| `ANTHROPIC_BASE_URL` | provider's address | Another address for the Anthropic API |
| `ANTHROPIC_DEFAULT_MODEL` | `claude-sonnet-5-6` | Default model for the Anthropic client |
| `LLM_RATE_LIMIT_ENABLED` | `1` | Set to `0` to disable rate limiting |
| `LLM_RATE_LIMIT_TOKENS_PER_MIN` | `250000` | Token bucket capacity (tokens per minute) |
| `LLM_RATE_LIMIT_ADAPTIVE` | `1` | Set to `0` to disable adaptive throttling |
| `LLM_RATE_LIMIT_REDUCTION_FACTOR` | `0.7` | Multiply budget by this on a 429 |
| `LLM_RATE_LIMIT_RECOVERY_FACTOR` | `1.1` | Multiply budget by this on recovery |
| `LLM_RATE_LIMIT_COOLDOWN_SECONDS` | `30` | Seconds to wait before attempting recovery |

## Troubleshooting

### Protobuf Stubs Not Generated

The SDK also logs why the bindings could not be loaded.

- If you installed the package, reinstall it:
  `pip install --force-reinstall sw4rm-sdk`
- If you work in a checkout, run `make protos` in its root.

### Child Processes Abort on Python 3.9

On Python 3.9, a program that starts other programs with `subprocess` while it uses gRPC
can lose connections (`Socket closed`), and the new process can end with status -6 before
it starts. Set `GRPC_ENABLE_FORK_SUPPORT=0` before you import `grpc` or `sw4rm`, unless a
forked child of yours uses gRPC. We saw no such failure on Python 3.12, where
`subprocess` does not run gRPC's fork handlers.

### Invalid State Transition

If you encounter `StateTransitionError`, check that your state transitions follow the valid transition matrix. For example:

```python
from sw4rm.exceptions import StateTransitionError
from sw4rm.runtime.agent import Agent

# ERROR: Cannot go directly from INITIALIZING to RUNNING
agent = Agent("id", "name")
try:
    agent.run()
except StateTransitionError as error:
    print(error, error.allowed_transitions)

# CORRECT: Must go through RUNNABLE and SCHEDULED first
agent = Agent("id", "name")
agent.start()           # INITIALIZING -> RUNNABLE
agent.schedule("t1")    # RUNNABLE -> SCHEDULED
agent.run()             # SCHEDULED -> RUNNING
```

### gRPC Connection Errors

Ensure services are running and accessible:

```bash
# Check if services are up
nc -zv localhost 50051  # Router
nc -zv localhost 50052  # Registry
nc -zv localhost 50053  # Scheduler

# If you run your own services on the default ports
nc -zv localhost 50055  # Worktree
nc -zv localhost 50056  # Tool
nc -zv localhost 50058  # Negotiation

# Start the reference Router, Registry and Scheduler
cd reference-services
bash start_services.sh --local
```

### Priority Validation Error

Task priority must be in range -19 to 20:

```python
import grpc
from sw4rm.clients import SchedulerClient

scheduler = SchedulerClient(grpc.insecure_channel("localhost:50053"))

# ERROR: Priority out of range
try:
    scheduler.submit_task(agent_id="w1", task_id="t1", priority=25)
except ValueError as error:
    print(error)

# CORRECT: Use valid priority
answer = scheduler.submit_task(agent_id="w1", task_id="t1", priority=10)
print(answer.accepted, answer.reason)
```

### Missing Type Hints

If your IDE complains about missing types, ensure you have the latest stubs:

```bash
pip install -e ".[dev]"
make protos
```

## Runtime-neutral policies

The `sw4rm_policies` package contains stdlib-only policy primitives for
quorum, confidence-weighted vote aggregation, and escalation decisions. Its
aggregation functions accept ordinary objects or neutral `Mapping` values,
so policy logic does not depend on the SDK, gRPC, protobuf, or a workflow
runtime. Existing applications may continue importing
`sw4rm.quorum_policy` and `sw4rm.negotiation_coordinator` as compatibility
surfaces. The optional [Temporal reference skeleton](examples/temporal/README.md)
is illustrative only: it has no default dependency and is not runtime-verified.

## Operational Contracts

For production deployments, see the **[Operational Contracts](../docs/OPERATIONAL_CONTRACTS.md)** documentation, which defines:

- Connection timeouts and keep-alive settings
- Retry policies and error handling
- Data consistency guarantees
- Idempotency contracts
- State persistence guarantees

These are protocol-level contracts that all SW4RM SDKs honor.

## Links

- Top-level README (overview and API): `../../README.md`
- Reference services: `reference-services/README.md`
- Operational Contracts: `../docs/OPERATIONAL_CONTRACTS.md`
- Rust SDK: `../rust_sdk/README.md`
- JavaScript SDK: `../js_sdk/README.md`
