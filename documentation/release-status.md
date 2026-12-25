# Release status and migration

The next release target is **0.7.0**. It is under development and has not been
published. The published Python, JavaScript, Rust, and Elixir packages remain
**0.6.0**, checked against their registries on 2026-09-04. Common Lisp also has
a 0.6.0 GitHub release. Local 0.6.1–0.6.7 values were development checkpoints;
they were not public package releases.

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
empty buffer. These changes warrant migration instructions rather than a
0.6.1 patch label.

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

A 0.6.0 consumer connected to the new reference router cannot send the new RPC
through its old client. Its messages can be repeatedly redelivered. A new client
calling the new RPC against an old server receives gRPC `UNIMPLEMENTED`. There
is no automatic mixed-version negotiation or silent downgrade.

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

## Demo agents and the A2A gateway

The JavaScript and Rust demo agents no longer run commands by default.
Set `SW4RM_DEMO_ALLOW_RUN=1` in the agent's own environment to allow it. Without
it, a run request gets the error `run_disabled` and nothing is started. A
`confirm` field in the message is not enough, because any sender can set it.
Allow this only on a machine where the agent may run commands from other senders.

The A2A gateway now needs a bearer token to accept connections from other
machines. The Compose file in the repository root publishes the gateway, so
Compose stops with an error unless `A2A_API_KEY` is set. Clients send it as
`Authorization: Bearer <key>`. Without a token, the gateway listens only on a
loopback address and refuses requests that come from a web page. See the
[gateway README](https://github.com/rahulrajaram/sw4rm/blob/master/a2a_gateway/README.md).

The gateway's `--port` option and port 50054 are gone, because nothing listened
there. Clients use the HTTP port, 8080 by default. Set `A2A_PUBLIC_URL` when they
reach the gateway at another address. Each message names its target agent in the
payload's `to` field. The router sends it to every agent, so an agent must ignore
messages addressed to another one.

## Persistence migration

A missing activity snapshot is a fresh start. A damaged or malformed
snapshot is an error. The Python and JavaScript persistent buffers expose an
explicit degraded-start option; it forfeits recovery evidence and must be chosen
by the application. That option covers damaged files only: permission
and lock errors are always raised, with their own type. Save failures propagate. JSON formats remain SDK-specific;
sharing a protocol does not make activity files interchangeable.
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
the log. Edits made directly to a record returned by the buffer are not saved;
use `ack` and `update_state`. Custom backends keep working, and can add
`save_changes` (`saveChanges` in JavaScript) to benefit.

Rust agents that share a working directory must each set their own file with
`AgentRuntime::with_activity_file`; the default is `sw4rm_activity.json` in the
working directory.

Filesystem durability depends on the selected backend and platform. The local
file implementations flush a temporary snapshot, atomically replace the target,
and sync its directory where supported. These are single-writer stores, not a
shared database. See [SDK coverage](protocol/implementation.md).

In Python, a failure to save activity now raises from `process_message` and from
the ACK manager's send methods. It is no longer reported as a handler or router
failure. The message may already have been sent, so do not resend it blindly.

Elixir's `delete_secret` can now return `{:error, reason}` when the change cannot be
saved. It used to return only `true` or `false`. In an `if`, that tuple
counts as true, so match on the result instead.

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

## Common Lisp deadlines

The `with-deadline` macro is gone. It did not stop code that ran too long. Set
the client's `:timeout-ms` instead.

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

See the dated [verification record](release-verification.md) for actual suite
results, artifact checks, reproduction commands, and remaining qualification gaps.

The release must pass version/proto consistency, package import checks, SDK
behavioral suites, shared numerical vectors, and documentation checks. Six
Python reference-stack crash scenarios have recorded passing results. They do
not certify every backend, platform, arbitrary side effect, or production load.

The 28-day operational observation target and optional Temporal experiment are
separate research objectives. The former is not complete; the latter has not
executed against Temporal. Neither establishes a comparative performance claim.
Publication is an explicit maintainer action after review; this development
checkpoint creates no release tags or registry uploads.
