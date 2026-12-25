# Audit Proofs

An audit proof ties three things together: an envelope, the agent that acted on
it, and the action. If any of them changes, the proof stops matching. All five
SDKs use the same format, so a proof made by one can be checked by another.

## Choose a kind of proof

| Kind | What a match shows | What it does not show |
|---|---|---|
| Simple (SHA-256) | The envelope, actor, action and time are the ones the proof was made for | Who made it. Anyone who can change the record can make a new proof for it |
| Keyed (HMAC-SHA256) | The same, and that a holder of the key made it | Which holder made it, if several share the key |

Use a simple proof to catch mistakes and damage. Use a keyed proof if someone
might change records on purpose. The key should be at least 32 random bytes and
be kept away from anyone who can edit the records.

Neither kind stops someone from deleting a record or replaying a real one. If
that matters, keep the records in storage that only allows appending.

## Make and check a proof

```python title="Fragment: needs envelope, key"
from sw4rm.audit import create_keyed_proof, verify_keyed_proof

proof = create_keyed_proof(envelope, "agent-1", "send", key=key)
assert verify_keyed_proof(envelope, proof, key=key)
assert not verify_keyed_proof({**envelope, "payload": b"other"}, proof, key=key)
```

| SDK | Simple | Keyed |
|---|---|---|
| Python | `create_simple_proof(envelope, actor_id, action)`, `verify_audit_proof(envelope, proof)` | `create_keyed_proof(..., key=key)`, `verify_keyed_proof(envelope, proof, key=key)` |
| JavaScript | `createSimpleProof(envelope, actorId, action)`, `verifyAuditProof(envelope, proof)` | `createKeyedProof(..., key)`, `verifyKeyedProof(envelope, proof, key)` |
| Rust | `create_simple_proof(&envelope, actor_id, action)`, `verify_audit_proof(&envelope, &proof)` | `create_keyed_proof(..., key)?`, `verify_keyed_proof(&envelope, &proof, key)` |
| Elixir | `create_simple_proof(envelope, actor_id: a, action: b)`, `verify_simple_proof(proof, envelope)` | `create_keyed_proof(envelope, key, opts)`, `verify_keyed_proof(proof, envelope, key)` |
| Common Lisp | `(create-simple-proof envelope :actor-id a :action b)`, `(verify-audit-proof proof envelope)` | `(create-keyed-proof envelope key ...)`, `(verify-keyed-proof proof envelope key)` |

Each check accepts only its own kind, so a simple proof cannot stand in for a
keyed one. A no-op proof is accepted only by the no-op auditor.

`InMemoryAuditor` makes keyed proofs when you give it a key and simple ones
otherwise. Also give it the ID of the agent using it. Without one it names the
envelope's producer, which is wrong for an agent that received the message.

## What a proof covers

A proof covers every envelope field that is sent, except `state`, which changes
while the message is handled. It does not cover `audit_proof`,
`audit_policy_id` or `effective_policy_id`, because they are never sent. A field
the SDK does not recognize is an error, so it cannot be left out unnoticed.

The proof itself is not part of the envelope schema. To let a receiver check
it, send the proof's ID, kind, data, actor, action and creation time separately,
for example in the payload of a later message.

The SDKs do not enforce `AuditPolicy`. Your application decides whether a proof
is required and what to do when one does not match.

## Format

`frame(a, b, ...)` writes each part as its length in bytes (8 bytes, big-endian)
followed by the part. Text is UTF-8 and integers are decimal text.

```text
envelope_hash = SHA-256(frame(
    "sw4rm-envelope-v1", message_id, idempotency_token, producer_id,
    correlation_id, parent_correlation_id, sequence_number, retry_count,
    message_type, content_type, content_length, repo_id, worktree_id,
    hlc_timestamp, ttl_ms, timestamp.seconds, timestamp.nanos, payload))

message = frame("sw4rm-audit-proof-v1", envelope_hash, proof_id, actor_id,
                action, created_at)

simple = SHA-256(message)
keyed  = HMAC-SHA256(key, message)
```

`envelope_hash` goes into `message` as 32 raw bytes. A missing text field or
payload is empty and a missing integer is `0`. A missing timestamp is two empty
parts, which differs from a timestamp of zero. `message_type` is its number.

Elixir and Common Lisp store the result as lowercase hex, the others as bytes.
Each SDK names the kinds in its own way:

| SDK | Simple | Keyed |
|---|---|---|
| Python, JavaScript, Rust | `"simple_hash"` | `"hmac_sha256"` |
| Elixir | `:sha256_hash` | `:hmac_sha256` |
| Common Lisp | `:sha256-hash` | `:hmac-sha256` |

The
[shared vectors](https://github.com/rahulrajaram/sw4rm/blob/master/tests/conformance_vectors/audit_proof_vectors.json)
give worked examples.
