# Implementation coverage

SW4RM has three distinct surfaces: normative protocol requirements, SDK helpers,
and running services. A generated client does not imply that its server exists.
The [source-derived RPC inventory](../reference/release-contract.md) lists the
wire contract; this page describes what the code does.

## Reference servers

| Service | Python reference implementation | Scope |
|---|---|---|
| Registry | `sdks/py_sdk/reference-services/hive/registry_service.py` | Agent registration, heartbeat, SQLite state |
| Router | `sdks/py_sdk/reference-services/hive/router_service.py` | Per-recipient queues, SQLite pending rows, consumer ACK and lease redelivery |
| Scheduler | `sdks/py_sdk/reference-services/hive/scheduler_service.py` | Records tasks and preemption requests in SQLite, and only logs shutdown requests. It starts and stops nothing and tells no agent; demo orchestration is separate |
| NegotiationRoom | `sdks/py_sdk/reference-services/coordination/negotiation_room_service.py` | SQLite/WAL proposal, vote, and decision storage and startup replay. No RPC records a decision: only code in the server's process can |
| Handoff | `sdks/py_sdk/reference-services/coordination/handoff_service.py` | In-memory handoff requests and status, lost on restart. No RPC gives the outcome to the requesting agent; `CancelDelegation` is not implemented |
| Workflow | `sdks/py_sdk/reference-services/coordination/workflow_service.py` | In-memory definitions and node state, lost on restart; it does not run nodes |
| Activity, Connector, HITL, Logging, Negotiation, ReasoningProxy, SchedulerPolicy, Tool, Worktree | No reference server | Wire contracts; some SDKs provide local helpers or examples |

The usual Docker Compose stack runs Registry, Router, Scheduler, and the A2A
gateway. NegotiationRoom, Handoff, and Workflow run together in a separate
coordination server (`coordination/server.py`). It listens on port 50060 by default, which is also the
SDKs' default logging port; change one of them (for example with
`COORDINATION_PORT`) to run both on one machine. JavaScript and Rust also contain
reference/demo servers; those do not inherit the Python router's durability
implementation. Use the Python reference router when testing the delivery
contract described in this release.

## SDK contract and runtime boundaries

All SDKs target the canonical root proto schema. Python, JavaScript, Rust, and
Elixir expose generated gRPC bindings; Common Lisp uses descriptor-derived
bindings and its native transport. Each SDK exposes all 57 canonical RPCs; see
the [SDK parity contract](../sdk-parity.md) for the complete interfaces and tests. The ACK API is exposed in each SDK, but transport availability and
platform support must be verified for the application being deployed.

| Capability | Meaning of parity | Evidence |
|---|---|---|
| Complete wire surface | Generated bindings expose the canonical services, messages, and enum values | Source-derived RPC inventory and per-SDK binding tests |
| Router delivery | Preserve int64 delivery sequence; acknowledge correct recipient; encode outcomes consistently | SDK router tests and reference router ACK tests |
| ACK lifecycle | Represent application ACK stages and delivery ACK separately; preserve the message attempt ID | Common proto, router ACK tests, and SDK lifecycle tests |
| Persistence | Explicit write/load failure; durable atomic snapshots on supported local backends | Per-SDK failure tests; Python process-kill scenarios |
| Idempotency | Preserve the three IDs and stable retry token; deduplicate according to each runtime’s documented boundary | Shared vectors and per-SDK retry/deduplication tests |
| Score aggregation | Keep named voting strategies and score summaries numerically consistent | Voting strategy tests and shared aggregation examples |
| Quorum | Expose quorum decisions independently from score weighting and critic authority | Negotiation and aggregation tests |

Complete wire surface, portable idempotency, score aggregation, and quorum
parity are defined with their full evidence in the
[SDK parity contract](../sdk-parity.md); this page records only the runtime
boundaries that differ when running against the reference stack.

Named voting strategies remain distinct from the shared score-summary function.
For example, an arithmetic-average strategy need not become confidence weighted.
Quorum is a rule for counting participating critics; it does not establish critic
independence, factual correctness, or authority to perform a deployment.

Python, JavaScript and Rust share the format of the activity file. Other persistence formats and local runtime APIs are language-specific. Filesystem
snapshot stores assume a single writer. Python/JS/Rust/Elixir/Lisp test results
must be reported separately; a passing Python crash test is not evidence for
another language. Lisp fsync support is explicitly platform dependent.

## Requirements that are not implemented guarantees

The specification includes security, scheduling, resource-control, HITL, and
operational requirements beyond the reference stack. In particular:

- The reference router is a single-process SQLite-backed service. It has no
  replicated consensus, high-availability failover, or arbitrary exactly-once
  side-effect guarantee.
- The Python, JavaScript, and Rust reference routers send each message to every
  known agent except the producer. They send an
  `ACKNOWLEDGEMENT` only to the producer of the message that it names. This profile does not implement general recipient
  addressing, durable offline
  actor activation, or per-recipient authorization.
- Consumer identity fields are not authentication. TLS, access policy,
  isolation, and deployment supervision require application/operator work.
- Routers do not deduplicate. They drop a message that waits longer than its
  `ttl_ms`, and send its producer a `FAILED` ACK if nobody received it. They send none if
  the message was itself an ACK, or if the producer never opened a stream or its queue is full.
- An agent never gets its own messages. The router keeps the queue of an agent that has
  gone away, until the queue is full or the messages expire.
- `AgentDescriptor` has no field for tool descriptors. Agents have to publish them another way.
- Error codes of the specification that are not in `ErrorCode`, such as
  `hitl_unavailable`, can be carried only as text.
- The Registry has no RPC to list agents or to find them by capability, and the
  Scheduler has none to read a task's status. Results travel as messages.
- The reference stack also has no dead letter queue, no NACK envelopes from the
  router, no broadcast when an agent joins or leaves, no timeouts for agent states,
  no preemption by communication class or rate limit for `PRIVILEGED` agents, no
  check for overlapping task scopes, and no `max_parallel_instances`.
- Worktree confinement, tool isolation and budgets, and the policy for an
  unavailable human are requirements for your own servers. Nothing here enforces them.
- The reference Workflow service stores definitions and state. It runs no
  node. Your code runs them, and reports each finished one with `ResumeWorkflow`.
- `communication_class` and a task's `scope` are stored and have no effect.
- `hlc_timestamp` is a placeholder in every SDK: it is the local clock's time with a
  host name, not a hybrid logical clock. Do not order events by it.
- Application ACK stages do not release router delivery rows automatically.
- A2A gateway endpoints are an implemented subset, not certification against
  every operation or the latest A2A release.
- Extension drafts are proposals. Their presence does not add wire fields or
  SDK behavior. See [extension status](extensions/index.md).

## How coverage stays current

The offline release-contract check verifies every version carrier, packaged
Rust proto copies, and source-generated reference pages. SDK suites exercise
behavior, including shared vectors. Package checks import built artifacts rather
than relying on an editable source tree. Documentation CI runs for source and
schema changes as well as prose changes.

These gates make drift visible. They do not replace review of security or
product claims; new claims need a named implementation and a test demonstrating
the promised failure behavior. See [documentation maintenance](../documentation-contract.md).
