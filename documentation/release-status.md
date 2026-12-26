# Release status and migration

This page says what changes for you when you upgrade from 0.6.0 to 0.7.0. The
registries below show which versions are published. Versions 0.6.1 to 0.6.7 were
development checkpoints and were never released.

| SDK | Package | Registry |
|---|---|---|
| Python | `sw4rm-sdk` | [PyPI](https://pypi.org/project/sw4rm-sdk/) |
| JavaScript/TypeScript | `@sw4rm/js-sdk` | [npm](https://www.npmjs.com/package/@sw4rm/js-sdk) |
| Rust | `sw4rm-sdk` | [crates.io](https://crates.io/crates/sw4rm-sdk) |
| Elixir | `sw4rm_sdk` | [Hex](https://hex.pm/packages/sw4rm_sdk) |
| Common Lisp | `sw4rm-sdk` ASDF system | [GitHub releases](https://github.com/rahulrajaram/sw4rm/releases) |

See the [generated inventory](reference/release-contract.md) for every local
version carrier. An SDK installation supplies a library. The reference servers
are separate processes and must be upgraded separately.

## Why 0.7.0

The pre-1.0 version policy uses minor releases for changes that affect
implementers. Delivery acknowledgements change what a consumer must do, and
persistence failures now surface instead of permitting silent recovery to an
empty buffer.

## Upgrade in this order

You need a short downtime. The reference services do not run as a group of old and
new versions, and one SQLite file must not have two servers.

1. **Stop the producers.** Let the consumers finish what is queued. The JavaScript
   and Rust reference routers keep messages in memory only, so what is still queued
   there is lost when they stop.
2. **Stop the consumers, the gateway and the services, then back up.** Copy the
   services' SQLite files (with their `-wal` and `-shm` files) and your agents'
   activity, secret and policy files. 0.7.0 reads the files of 0.6.0. 0.6.0 cannot be
   relied on to read files that 0.7.0 has written.
3. **Upgrade the services,** then start them. See [Services](#services).
4. **Upgrade every consumer,** and let it call `AckDelivery`. See
   [Upgrade the router and consumers together](#upgrade-the-router-and-consumers-together).
5. **Upgrade the producers.**
6. **Upgrade the A2A gateway last.** It now fails a task if the agent does not
   acknowledge the message within 10 seconds, so the agents must be ready first.

If you cannot upgrade everything at once, these pairs work with limits:

| Router | Consumer | What happens |
|---|---|---|
| 0.7.0 | 0.6.0 | The consumer cannot acknowledge. It gets every message again when the lease ends (30 seconds by default, `SW4RM_DELIVERY_LEASE_SECONDS`). Its queue never empties, and once it is full, new messages for it are skipped |
| 0.6.0 | 0.7.0 | Messages arrive, with `StreamItem.seq` 0. `AckDelivery` fails with `UNIMPLEMENTED`. The JavaScript client logs a warning and returns `recorded: false` instead |

**To go back,** stop everything, restore the copies and install 0.6.0 again.
Messages accepted since the backup are lost.

## Every SDK

- **Router delivery needs an acknowledgement.** This is the main change; the steps are
  [below](#upgrade-the-router-and-consumers-together).
- **ACK envelopes now reach the producer.** The reference routers send an
  `ACKNOWLEDGEMENT` only to the producer of the message that it names. A
  producer must have an open stream to get it, and must acknowledge its delivery too.
- **No call that could take effect twice is retried by default.** JavaScript, Elixir and
  Common Lisp used to try every call three times.
- **A message can have at most 4 MiB** (4,194,304 bytes), with everything that the router
  adds. Sending a larger one fails with the gRPC status `RESOURCE_EXHAUSTED`. If it fits only
  without what the router adds, the reference routers answer `accepted=false` with
  `OVERSIZE_PAYLOAD: the message is over 4194304 bytes`. The JavaScript client had no
  limit in 0.6.0; now it does not send such a message, and no setting changes that.
  Send a reference to larger data.
- **A silent connection is noticed.** In Python, JavaScript and Rust, an open stream fails if
  the server does not answer a ping, sent every 310 seconds. In Python, this needs a
  channel from `channel_with_interceptors`. `stream_keepalive_s` and `streamKeepaliveMs`
  had no effect in 0.6.0, and their default was 60 seconds. If you set them, use 300 seconds
  or more: servers close connections that ping more often.
- **A final ACK stage stays.** A later or earlier ACK for the same message no longer
  changes the record.
- **A person's decision has its own time limit.** `HitlClient` in Python and Rust
  waits without a limit, as before; JavaScript, Elixir and Common Lisp do not. A timeout
  is never an approval. See [HITL](clients/hitl.md#how-long-a-decision-may-take).
- **LLM clients:** the default models are `claude-sonnet-5-6` and `openai/gpt-oss-120b`,
  because the providers retired the old ones. A temperature is sent only if you set
  it. The default limit for an answer from Anthropic is 16,000 tokens. A redirect is an
  error.
- **New state files can be read by their owner only.** A file that cannot be
  read is not overwritten. In Python, JavaScript, Rust and Common Lisp, only one process
  at a time may write an activity file.
- **Audit proofs of 0.6.0 are not valid any more.** See [Audit proofs](#audit-proofs).

## Python

The published 0.6.0 package has no generated protobuf code, so it cannot call a
service. If you ran 0.6.0 from a checkout and generated that code, these changes apply:

| 0.6.0 | 0.7.0 | What to do |
|---|---|---|
| Calls waited without a limit, except in `RegistryClient` and `ConnectorClient` | A unary call ends after 30 seconds. Streams and `HitlClient` have no limit | Pass `timeout=` (seconds) to the client |
| A failed call raised `grpc.RpcError` | It raises an error that is both `grpc.RpcError` and `sw4rm.exceptions.RPCError`; a deadline is also `sw4rm.exceptions.TimeoutError` | Nothing |
| `sw4rm.buffer_strategy`, `strategy=` | Removed | Use `max_items` and `evict_finished` |
| A damaged activity file loaded as empty | `ActivityBufferLoadError` | Repair it, or choose `load_failure_mode="empty"` |
| `HandoffClient(channel)` | `ValueError`: the client never used it | `HandoffClient()`. See [Deprecations](migration/deprecations.md) |
| `request_handoff` without a target | `ValueError` | Set `to_agent` |
| `serialize_context` wrote `NaN` and infinity, which are not JSON | `ValueError` | Replace them, for example with `None`. Old contexts can still be read |
| `constants.CREATED` | Removed | Use `SENT` |
| Default addresses with `http://` | Plain `host:port` | Do not cut off a scheme |
| `channel_with_interceptors("https://…")` used clear text | `ValueError` unless `secure=True` | Pass `secure=True` for TLS |
| `verify_proof(proof)` | `verify_proof(envelope, proof)` | Change your own auditors too |
| Acceptance by the router was recorded as `FULFILLED` | The message stays open until its receiver's ACK arrives | Pass ACKs to `process_incoming_ack` and call `reconcile_acks` regularly |
| `process_message` ran a repeated message again | It repeats the recorded outcome | |
| `NegotiationCoordinator` approved on the average alone | No approval if fewer than 80 % of the critics passed the artifact, or without votes. A confidence below 0.3 escalates | Expect more revisions |

## JavaScript and TypeScript

The published 0.6.0 package cannot create a client: its ES module fails to load, and
its CommonJS build throws in the constructor. For code that ran from a checkout:

| 0.6.0 | 0.7.0 | What to do |
|---|---|---|
| The default activity file was `sw4rm_activity.json` | `sw4rm_activity_js.json`. The old file is not read, and a warning says so | Rename the file to keep its records |
| Three attempts for each call | One | Set `ClientOptions.retry`. A tool call follows `policy.max_retries` |
| `@grpc/grpc-js` 1.10 or later | 1.14.1 or later | Update it if you pin it |
| Any address string | `host:port`. `https://` is an error, because the SDK has no TLS | Correct the address |
| `MaxEntriesStrategy`, `BufferStrategy`, `strategy` | Removed | Use `maxItems` and `evictFinished` |
| `setWagglePolicy`, `getWagglePolicy` | `setNegotiationPolicy`, `getNegotiationPolicy` | Rename |
| `buildEnvelope` accepted integers that JavaScript cannot represent exactly | An error | Pass them as strings |
| Every envelope had `sequence_number` 1 | Numbers count up for each producer in the process | |
| Received envelopes had the type of sent ones | `EnvelopeWire`: enum names and 64-bit integers are strings | Change the types |
| A message without a handler was dropped in silence | It is `REJECTED` | Register a handler |
| A tool stream could end early without an error | An error unless the final frame arrived and no frame is missing | Handle the `error` event |
| `requestHandoff` without a target waited | An error | Set `toAgent` |
| A workflow node could finish before its dependencies | An error | Finish the dependencies first |

## Elixir

| 0.6.0 | 0.7.0 | What to do |
|---|---|---|
| `grpc` 0.11 and `protobuf` 0.14 | `grpc` 1.1 and `protobuf` 0.17.1 | Update both. If you also run a gRPC server, add `grpc_server` |
| You started `GRPC.Client.Supervisor` and `Sw4rm.Transport.ChannelManager` | They start by themselves | Remove them from your supervision tree |
| `https://` addresses were used in clear text | An error | Use `host:port`, and a tunnel on untrusted networks |
| Three attempts | One, for a call that could take effect twice | Pass `:retry` |
| Streams ended at the deadline | No deadline | |
| Every envelope had `sequence_number` 1 | Each gets a higher number | |
| `Handoff.complete/3` worked at any time | `{:error, :not_accepted}` before the handoff is accepted | |
| `Workflow.update_node/5` ignored dependencies | It refuses to run a node before they are `:completed` | |
| `Workflow.submit/2` took an empty graph, and replaced a workflow with the same ID | `{:error, :no_root_node}` and `{:error, :already_exists}` | Give every run its own ID |
| A decision could be replaced | `decide/3` refuses a second one | |
| `delegate_to_swarm` worked without a deadline | Raises unless `budget.deadline_epoch_ms` is set | Set it |
| Cancelling a delegation reached its whole tree | Only its direct children | Cancel deeper ones yourself |
| `delete_secret` returned `true` or `false` | Also `{:error, reason}`, which counts as true in an `if` | Match on the result |
| The secrets backend started with a file that others could read | It refuses to start if it cannot make the file private | |
| A task priority of any value | An error outside -19 to 20 | |

## Common Lisp

| 0.6.0 | 0.7.0 | What to do |
|---|---|---|
| Three attempts for each call | One | `:retry-max-attempts` |
| `https://` in clear text | An error without a TLS channel | `make-grpc-channel` with `:tls` |
| `with-deadline` | Removed. It did not stop code that ran too long | Set the client's `:timeout-ms` |
| `cancel-task`, `get-task-status` (not exported) | Removed. No RPC existed for them | |
| `create-simple-proof` took `:proof-type` | Removed | |
| Fewer exported names | More, such as `connect`, `disconnect` and `save-records` | They can clash with yours if your package uses `:sw4rm-sdk` |
| Emoji and other characters above U+FFFF were written wrongly to state files | Written correctly. An old file with two possible readings is an error | Choose the reading that the error offers |

## Rust

| 0.6.0 | 0.7.0 | What to do |
|---|---|---|
| No minimum Rust version | 1.89 | Update the toolchain |
| `EnvelopeData.timestamp_seconds` and `timestamp_nanos` | `timestamp: Option<WireTimestamp>` | Change struct literals, or use `EnvelopeBuilder` |
| | New field `EnvelopeData.parent_correlation_id`, new variant `Error::Persistence` | Add them to struct literals and exhaustive matches |
| Heartbeat `health` was a `HashMap` | `BTreeMap`, as are all generated map fields | Change the type |
| `envelope_state::CREATED` | Removed | Use `SENT` |
| Calls waited without a limit, except in `ConnectorClient` | `Error::Timeout` after 30 seconds. Streams and `HitlClient` have no limit | `with_timeout` of the client, `AgentConfig::timeout_ms` for the runtime |
| `https://` addresses | An error, because the SDK has no TLS | Use `host:port` or `http://host:port` |
| A refused task, preemption, shutdown, tool registration or worktree binding returned `Ok` | An error | Handle it |
| `AgentRuntime::run` reported no error when the message stream ended | `Err`, also when a handler panics | Restart the agent, for example with a supervisor |
| `_auto_ack` of `AckLifecycleManager::new` recorded a message as fulfilled when the router accepted it | No effect. The receiver's ACK decides | Pass ACKs to `process_incoming_ack` and call `reconcile_acks` regularly |
| The default activity file was `sw4rm_activity.json` | `sw4rm_activity_rust.json`. The old file is not read, and a warning says so | Rename the file to keep its records |
| A damaged state file could load as empty | An error, also for a file in a newer format | Repair or move the file |
| An LLM or tool stream that broke off looked complete | The last item is an error | Handle it |

## Services

These apply to the Python, JavaScript and Rust reference services, unless a point says
otherwise.

- **They listen on 127.0.0.1.** 0.6.0 listened on all addresses. Set
  `REFERENCE_BIND_HOST=0.0.0.0` to open them to the network, only behind your own
  access control. The Compose files publish the ports on 127.0.0.1 too.
- **Containers run as user 10001,** not as root. The Compose files give old volumes to
  that user when they start. For a volume that you mount yourself, change the owner:

  ```bash
  docker run --rm -v <volume>:/state alpine chown -R 10001:10001 /state
  ```

- **`accepted=false` has more reasons.** The router refuses an empty `producer_id`, an ACK
  for a message that it does not know, and a message for which every queue is full.
  `reason` starts with a code such as `BUFFER_FULL`.
- **The Python router discards stored messages over 4 MiB** that 0.6.0 had accepted, and logs
  `Discarding oversized message`. They could never be delivered, and blocked their consumer.
- **`ttl_ms` counts.** A message that waits longer is dropped. If nobody received it, the
  producer gets a `FAILED` ACK with `ttl_expired`.
- **The registry keeps silent agents.** 0.6.0 removed them after 300 seconds.
- **The scheduler refuses** a priority outside -19 to 20. The Python one also refuses the
  ID of a task that is still in its list. It starts LLM calls for messages only with
  `SW4RM_DEMO_ALLOW_LLM=1`.
- **The coordination server** lets only the target answer a handoff, applies its
  `timeout`, and completes only accepted ones.
- **The Python services with JWT authentication** do not start with a secret under
  32 bytes, an unknown value of `REFERENCE_AUTH_ENABLED`, or a policy file that it cannot use. Tokens need `exp`.
  The coordination server applies the same settings now.
- **The Python servers limit calls that stay open.** See
  [Limits](#limits-in-the-python-reference-servers).

The JavaScript and Rust demo agents no longer run commands by default. Set
`SW4RM_DEMO_ALLOW_RUN=1` in the agent's own environment to allow it. Without it, a run
request gets the error `run_disabled` and nothing is started. A `confirm` field in the
message is not enough, because any sender can set it. Allow this only on a machine
where the agent may run commands from other senders.

## A2A gateway

- **A task follows the agent's ACKs.** In 0.6.0 it became `working` when the router took the
  message, and never `completed`. Now it stays `submitted` until the target sends
  `RECEIVED`, and ends with its final ACK. Let your agents send
  [application ACKs](protocol/acks.md) to use the gateway.
- **Tasks fail when the agent is silent:** after 10 seconds without any ACK
  (`--ack-timeout`) or 300 seconds without a final one (`--task-timeout`).
- **`CancelTask` only asks.** The state becomes `canceled` when the agent reports it.
- **Other machines need a token.** Without `A2A_API_KEY`, the gateway listens only on a
  loopback address and refuses requests from web pages. The Compose file in the
  repository root stops with an error if the variable is not set. Clients send
  `Authorization: Bearer <key>`.
- **`--port` and port 50054 are gone,** because nothing listened there. Use `--http-port`,
  8080 by default. Set `A2A_PUBLIC_URL` when clients reach the gateway at another address.
- **Requests have limits:** 4 MiB, and 100 open connections.

Each message names its target in the payload's `to` field. The router sends it to every
agent, so an agent must ignore messages for another one. See the
[gateway README](https://github.com/rahulrajaram/sw4rm/blob/master/a2a_gateway/README.md).

## Upgrade the router and consumers together

1. Generate or install bindings for the 0.7.0 contract in every consumer.
2. Preserve `StreamItem.seq` alongside the envelope. It is a router delivery
   identifier, distinct from `Envelope.sequence_number`.
3. Complete processing or durably hand responsibility to another component.
4. Persist the completion/deduplication record when using a persistent buffer.
5. Call `AckDelivery` with the receiving agent ID and delivery sequence.

Successful acknowledgement releases that recipient's pending row. Duplicate,
unknown, wrong-recipient, or expired-to-pending acknowledgements return
`recorded=false`. A permanent-failure acknowledgement deliberately discards
that delivery; it is not a retry request. To retry, leave the delivery unacked.
The exact RPC path is `/sw4rm.router.RouterService/AckDelivery` with
`DeliveryAckRequest{agent_id, seq, message_id, outcome}`; per-SDK call examples
are in [SDK parity](sdk-parity.md).

Preserve int64 sequences exactly; JavaScript represents them as strings.
The router validates recipient names but does not authenticate their ownership.
Operate the reference stack inside a trusted boundary.

## Delivery is separate from completion

`AckDelivery` releases router storage. An `Ack` envelope describing `READ` or
`FULFILLED` reports application progress. Sending one does not perform the
other. See [acknowledgements](protocol/acks.md).

```mermaid
sequenceDiagram
    autonumber
    participant R as Router
    participant C as Consumer
    participant Pr as Producer
    R->>C: StreamItem (seq)
    note over C: crash / delayed processing<br/>before AckDelivery
    R->>C: StreamItem (seq) — redelivery
    C->>R: AckDelivery (agent_id, seq)
    R-->>C: recorded=true — pending row released
    C-->>Pr: Ack envelope (stage=READ, then FULFILLED)<br/>separate path — reports application progress
```

At-least-once delivery permits duplicate processing. A flushed completion token
can suppress a later duplicate, but the effect and token are not one transaction.
If a process dies between an external effect and recording completion, that
effect can happen again. Use an idempotent downstream operation or a transaction
covering both effect and completion when that distinction matters.

## Policy result alignment

For `fail_with_abstain`, Python's `all_votes` now includes the generated abstain
records, matching the shared SDK contract. The injected records remain available
on the action and are dictionaries; downstream aggregation must accept them.
The default fraction of 0.5 means at least half after rounding up, not a strict
majority for an even-sized critic set. Quorum counting ignores duplicate votes and
votes from critics who were not requested, but applications must validate the
input votes before aggregating their scores.

A critic listed twice in the roster now counts once, in all five SDKs. The
number of expected votes, the threshold and the injected abstain votes all use
the roster without repeats. Listing a critic twice no longer gives it extra weight.

Invalid quorum rules are now rejected. A minimum vote count must be a whole
number, zero or more. A fraction must be a finite number, zero or more. An
unknown failure action is an error too.

## Persistence migration

A missing activity snapshot is a fresh start. A damaged or malformed
snapshot is an error. The Python and JavaScript persistent buffers expose an
explicit degraded-start option; it forfeits recovery evidence and must be chosen
by the application. That option covers damaged files only: permission
and lock errors are always raised, with their own type. Save failures propagate. Python, JavaScript and Rust
read each other's activity files; other state files are for one SDK. Only one process at
a time may write a file, so give each agent its own. A second process of the same SDK
gets an error, except in JavaScript on macOS and in Python on Windows. Agents that use
different SDKs can run side by side: their default files have different names.
An unreadable file or line is an error, except a last line that a crash cut off: that
unfinished save is dropped. No SDK notices a changed byte that still leaves valid JSON.
Python reads the previous payload marker and writes an explicit list of encoded
byte fields for payloads and audit proofs. Older readers do not understand that
new marker; do not assume snapshots written by 0.7.0 can be read after downgrading.

A full activity log no longer stops the Python ACK manager or the Rust agent
runtime from handling or acknowledging messages. Both drop the oldest finished
records and keep unfinished ones; dropping a record also forgets its
idempotency token. If only unfinished records remain, messages are handled
untracked and a warning is logged. The final ACK now also finishes the received
message's own record, with a note if the router did not accept the ACK. Buffers
used directly still reject new records when full unless eviction is enabled.

The Python and Rust SDKs no longer acknowledge ACK envelopes. The Rust runtime
used to pass them to `Agent::on_message`; it now calls `Agent::on_ack`, which
does nothing by default. Move any ACK handling there.

JavaScript's in-memory `ACKLifecycleManager` now keeps at most 10,000 messages.
It drops finished entries first, then the least recently updated ones. Set
`maxEntries` to change the limit.

JavaScript envelopes built as an ES module now carry the machine's host name in
the default `hlc_timestamp`; they used to say `browser`. The JavaScript LLM
clients close the response when a caller stops reading a stream early, and a
failed request no longer keeps the process alive until its timeout.

JavaScript's `sendMessageWithAck` now catches an ACK that arrives before the
router's own reply, and no longer polls. Rust agents send every heartbeat over
one connection and log a failure to connect.

Secret, policy and worktree files now have the same protection against a crash
or power loss as activity snapshots. The Rust, Elixir and Common Lisp secret
stores report a damaged file as an error, as Python and JavaScript already did.
They used to treat it as empty and erase it on the next write. If the path is a
symbolic link, saving replaces the link, not the file it points to.

The Python reference services and the A2A gateway now sync their SQLite log on
every commit, so a message the router has accepted survives a power loss as well
as a crash. This makes each commit slower. The JavaScript and Rust reference
routers still keep messages in memory only.

Python, JavaScript and Rust activity buffers no longer rewrite the whole file
for every ACK. A save adds the changed records to `<file>.journal` and rewrites
the snapshot only once that log has grown as large. Existing files load as they
are. Before going back to an older SDK, call the persistence backend's full
save (`save_records`, or `save` in JavaScript), because older versions ignore
the log. In Python and JavaScript, 0.6.0 then reads payloads as base64 text instead of bytes. Edits made directly to a record returned by the buffer are not saved;
use `ack`, or `update_state` in Python (`updateState` in JavaScript). Rust has
only `ack`. Custom backends keep working, and can add
`save_changes` (`saveChanges` in JavaScript) to benefit.

Rust agents that share a working directory must each set their own file with
`AgentRuntime::with_activity_file`; the default is `sw4rm_activity_rust.json` in
the working directory.

Filesystem durability depends on the selected backend and platform. The local
file implementations flush a temporary snapshot, atomically replace the target,
and sync its directory where supported. These are single-writer stores, not a
shared database. See [SDK coverage](protocol/implementation.md).

In Python, a failure to save activity now raises from `process_message` and from
the ACK manager's send methods. It is no longer reported as a handler or router
failure. The message may already have been sent, so do not resend it blindly.

File-based policy stores now report a damaged policy file as an error and leave
it unchanged. Before, a later save could overwrite it, and Python and Rust left it
out of `list_policies`. Now `list_policies` fails there until the file is repaired
or removed. In Common Lisp the error comes when the store is created.

## Python agents and acknowledgements

A completed Python `Agent` can take another task: call `ready()` to go from
COMPLETED to RUNNABLE. No state is final any more, so `is_terminal()` always
returns false. Compare `state` with `AgentState.COMPLETED` instead.

`ACKLifecycleManager.process_incoming_ack` raises `ValueError` when it cannot
read an ACK. `process_message` catches this, logs a warning and returns a result
with `success=False`.

## Known deviations

In these places the reference implementation and the
[specification](protocol/spec.md) differ, or the texts contradict each other. Neither
side has been changed to fit the other, and which one will change is not decided.
If you write your own service or agent, do not rely on either side here without a
test. [Implementation coverage](protocol/implementation.md) lists the parts of the
specification that the reference services do not have at all.

| Subject | Specification | Reference implementation | Source |
|---|---|---|---|
| Deduplication | §11.2: the Router deduplicates by idempotency token, or by producer and sequence number | No reference router deduplicates. The proto assigns it to the consumer | [`router.proto`](https://github.com/rahulrajaram/sw4rm/blob/master/protos/router.proto) |
| Outcome of a duplicate | §11.2: return the cached outcome. The example in D.2 and [advanced patterns](protocol/advanced-patterns.md): `DUPLICATE_DETECTED` | No reference service or client returns either. The router delivers a duplicate again; the application looks up the token | [`activity_buffer.py`](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/py_sdk/sw4rm/activity_buffer.py) |
| Message ID of a retry | §11.3: every retry has a new `message_id` | The optional retry of the JavaScript and Elixir clients sends the same envelope again. The one of Common Lisp makes a new ID. Python and Rust do not retry a send | [`router.ts`](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/js_sdk/src/clients/router.ts) |
| Correlation ID | §11.3: a UUIDv4. The example in D.1 has `wf-1111` | The SDKs make a UUIDv4 if you give none. No SDK or router checks yours | [`envelope.py`](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/py_sdk/sw4rm/envelope.py) |
| `content_length` | §5.4: declare it, for checks before admission. [Messages](protocol/messages.md): it must match the payload. No text says who checks | The SDKs set it when they build an envelope. No SDK or router compares it with the payload | [`router_service.py`](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/py_sdk/reference-services/hive/router_service.py) |
| Return of ACK envelopes | §11.1 and D.1: the Scheduler and Router receive and reconcile ACKs | The routers pass an ACK on to the producer. Nothing reconciles it for the producer | [`router.rs`](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/rust_sdk/reference-services/src/router.rs) |
| Order of delivery | §4: communication is reliable and ordered | A redelivered message can arrive after later ones | [`router_service.py`](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/py_sdk/reference-services/hive/router_service.py) |
| Default deadline | [Operational contracts](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/docs/OPERATIONAL_CONTRACTS.md) 2.2: 30 seconds for all RPC calls | `HitlClient` in Python and Rust waits for the person without a limit. A limit can be set, in Python with its documented `timeout`. Message streams have no deadline. Elixir has its own default for some calls, such as 5 minutes for a HITL decision | [`hitl.py`](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/py_sdk/sw4rm/clients/hitl.py) |
| Full queue | §13: reject, and send a NACK | The routers skip the full queue. If no queue has room, it answers `accepted=false`. It sends no NACK | [`router_service.py`](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/py_sdk/reference-services/hive/router_service.py) |
| Heartbeats | §14: the Scheduler sends them and agents respond | Agents call `Heartbeat` on the Registry | [`registry.proto`](https://github.com/rahulrajaram/sw4rm/blob/master/protos/registry.proto) |
| Registration | §2 and §8: with the Scheduler. §14: with the Registry, including tool descriptors; join and leave events are broadcast | With the Registry. The descriptor has no tool descriptors, and there are no events | [`registry.proto`](https://github.com/rahulrajaram/sw4rm/blob/master/protos/registry.proto) |
| Return from a worktree switch | §16.2: when the time expires, or on `SWITCH_REVOKE` | `WorktreeService` has no RPC for a revoke | [`worktree.proto`](https://github.com/rahulrajaram/sw4rm/blob/master/protos/worktree.proto) |
| Workflow with a cycle | §17.7: fails with `error_code=workflow_cycle_detected` | `CreateWorkflowResponse` has no error code. Its `error` text starts with `workflow_cycle_detected` | [`workflow.proto`](https://github.com/rahulrajaram/sw4rm/blob/master/protos/workflow.proto) |
| Workflow triggers | §17.7: events, schedules or a person start a node | The Python engine and the reference service only store the type | [`engine.py`](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/py_sdk/sw4rm/workflow/engine.py) |
| Handoff without a target | §17.6: an empty `to_agent` means routing by capability | The Python reference service refuses it | [`handoff_service.py`](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/py_sdk/reference-services/coordination/handoff_service.py) |
| Error codes | §8, §15 and §17 name codes such as `init_timeout` and `hitl_unavailable` | The `ErrorCode` enum has no value for them | [`common.proto`](https://github.com/rahulrajaram/sw4rm/blob/master/protos/common.proto) |
| HITL timeout | §15.1: the Scheduler applies the configured fallback, which may be auto-resolve, and records it. [Services](protocol/services.md): a timeout never becomes an approval | The Scheduler has no fallback. The client's call ends with an error, and your code decides | [`hitl.py`](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/py_sdk/sw4rm/clients/hitl.py) |
| HITL examples | §15.2, not normative: `invocation_id`, `deadline_ts` and others | `HitlInvocation` has `reason_type`, `context`, `proposed_actions` and `priority` | [`hitl.proto`](https://github.com/rahulrajaram/sw4rm/blob/master/protos/hitl.proto) |
| Tool message examples | §18.2, not normative: `args` and `execution_policy` in the payload | The SDK registries check `tool_name` and `arguments` | [`content_types.py`](https://github.com/rahulrajaram/sw4rm/blob/master/sdks/py_sdk/sw4rm/content_types.py) |
| Tool policy values | §18.5: upper-case values such as `DENY_ALL` | The comments in the proto show others, such as `egress_restricted` | [`tool.proto`](https://github.com/rahulrajaram/sw4rm/blob/master/protos/tool.proto) |

## Limits in the Python reference servers

The router and the coordination server now limit calls that stay open. Further
calls get `RESOURCE_EXHAUSTED`.

| Setting | Limits | Default |
|---|---|---|
| `REFERENCE_ROUTER_MAX_STREAMS` | Open router streams | 200 |
| `COORDINATION_MAX_WAITERS` | `WaitForDecision` calls waiting at once | 200 |

The coordination server listens on 50060 by default, which is also the SDKs'
default logging port. To run both on one machine, change one of them, for
example with `COORDINATION_PORT`.

The Docker images of the Python services and the gateway contain protobuf 4, which has
the advisory [GHSA-7gcm-g887-7qv7](https://github.com/advisories/GHSA-7gcm-g887-7qv7) for its
JSON parser. SW4RM does not call that parser. Outside the images, protobuf 5 and 6 work too.

## Audit proofs

In 0.6.0 the audit check accepted any 32 bytes, or any no-op proof, for any
envelope in Python, JavaScript and Rust. A proof now matches only the envelope,
actor and action it was made for. See [Audit Proofs](clients/audit-proofs.md).

To upgrade:

- Discard old proofs. They do not match the new format.
- Pass the envelope when checking a proof. In Python, `Auditor.verify_proof`
  takes `(envelope, proof)`, and JavaScript and Rust follow the same order. Your
  own auditors need the new argument too.
- In Rust, also pass the actor and action to `create_simple_proof`. `AuditProof`
  has two new fields, `actor_id` and `action`.
- In Common Lisp, `create-proof` methods must accept `&key action`.
- In Elixir and Common Lisp, a proof can only be made for an envelope. Any other
  key in the map or property list is an error.
- Use a keyed proof if someone might change records on purpose.

## Validation and publication

See the dated [verification record](release-verification.md) for suite results,
artifact checks, reproduction commands, and remaining qualification gaps.

The release must pass version/proto consistency, package import checks, SDK
behavioral suites, shared numerical vectors, and documentation checks. Six
Python reference-stack crash scenarios have recorded passing results. They do
not certify every backend, platform, arbitrary side effect, or production load.

The 28-day operational observation target and optional Temporal experiment are
separate research objectives. The former is not complete; the latter has not
executed against Temporal. Neither establishes a comparative performance claim.
