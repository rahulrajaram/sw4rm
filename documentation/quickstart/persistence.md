# 2.6 Persistence and Recovery

This page describes the Python activity-buffer backends. Other SDKs have their
own snapshot formats and APIs; see [implementation coverage](../protocol/implementation.md)
and the SDK READMEs. A stored activity record is not a transaction with an
arbitrary external effect.

## JSON snapshots

```python
from pathlib import Path
from sw4rm.activity_buffer import PersistentActivityBuffer
from sw4rm.persistence import JSONFilePersistence

state_dir = Path(".sw4rm-state")
state_dir.mkdir(parents=True, exist_ok=True)
buffer = PersistentActivityBuffer(
    persistence=JSONFilePersistence(str(state_dir / "activity.json")),
    dedup_window_s=3600,
)
```

The first save writes a full snapshot. Each later save adds only the changed
records to a log next to it, `activity.json.journal`, and syncs the log before
it returns. Saving one ACK therefore costs the same however full the buffer is.
Once the log reaches the size of the snapshot, or 64 KiB if the snapshot is
smaller, the next save writes a new snapshot and starts a new log.

A snapshot goes to a temporary file, which is flushed and then atomically
replaces the current one. The containing directory is synced on supported local
filesystems. If a crash cuts off the last line of the log, loading drops that
one unfinished save and keeps every save that returned. Any other line that cannot be
read is an error. There is no checksum: a changed byte that leaves valid JSON is not noticed.

**Move, copy, restore or delete the two files together.** A log that belongs to another
snapshot, for example after you restore only an older snapshot, is an error, and no file
is changed. If only the log is missing, loading returns the last full snapshot without an
error, and the later changes are lost.

The Python, JavaScript and Rust SDKs all save this way and can read each other's files,
with one writer at a time. The Elixir and Common
Lisp backends write a full snapshot on every save. In Common Lisp, save
`(list-buffer-activities buffer)` with `save-records`. `load-records` returns association
lists, and does not put ACK records back into the ACK manager.

It assumes one writer. A missing file means a fresh buffer; damaged or
malformed state raises `ActivityBufferLoadError`. In Python and JavaScript, a file that cannot be
reached, for example because of a permission or a lock, raises its own error in
either load-failure mode. Save errors propagate.

```mermaid
flowchart LR
    A[Save requested] --> L{"Log below its limit?<br/>(snapshot size, at least 64 KiB)"}
    L -- yes --> J[Append changed records and fsync log]
    J --> S([changes durable])
    L -- no --> B[Write temporary file]
    B --> C[Flush file]
    C --> D[Atomically replace current snapshot]
    D --> E[fsync containing directory]
    E --> F([snapshot durable])
```

```mermaid
flowchart TD
    S[Startup] --> M{"Snapshot file present?"}
    M -- no --> F[Fresh empty buffer]
    M -- yes --> O{"Can it be opened and read?"}
    O -- no --> P["Permission, lock or I/O error"]
    O -- yes --> R{"Well-formed?"}
    R -- yes --> L[Restore buffer state]
    R -- no --> G{"load_failure_mode"}
    G -- "raise (default)" --> E["ActivityBufferLoadError"]
    G -- "empty" --> F
```

Python exposes an explicit degraded startup option:

```python
from sw4rm.persistence import JSONFilePersistence
from sw4rm.activity_buffer import PersistentActivityBuffer

buffer = PersistentActivityBuffer(
    persistence=JSONFilePersistence(".sw4rm-state/activity.json"),
    load_failure_mode="empty",
)
```

This logs degraded recovery and starts empty. It forfeits the persisted
completion/deduplication history; it is not automatic recovery from corruption.
Keep the default error behavior when the previous state matters.

## SQLite snapshots

```python
from pathlib import Path
from sw4rm.activity_buffer import PersistentActivityBuffer
from sw4rm.persistence import SQLitePersistence

state_dir = Path(".sw4rm-state")
state_dir.mkdir(parents=True, exist_ok=True)
buffer = PersistentActivityBuffer(
    persistence=SQLitePersistence(str(state_dir / "activity.sqlite3")),
    dedup_window_s=3600,
)
```

SQLite uses WAL and synchronous commits. A save updates only the changed rows, in
one transaction; this is intended for modest local write rates. The state directory
must already exist. SQLite support is not a general production-readiness claim,
a distributed store, or evidence of multi-writer buffer coordination.

## Buffer operations and deduplication

Change records through the buffer's own methods. It saves the records it knows
have changed, so an edit made directly to a returned record is not saved.

A custom backend needs only `save_records`, `load_records` and `clear`. Add
`save_changes(changed, removed)` to store changes without a full save. Return
`False` from it when a full save is due.

The buffer keeps incoming and outgoing records separate from the Router's
pending-delivery rows. These operations are useful when implementing a restart
reconciliation loop:

```python title="Fragment: needs buffer, envelope, message_id, token"
buffer.record_incoming(envelope)
buffer.record_outgoing(envelope)
buffer.ack({
    "ack_for_message_id": message_id,
    "ack_stage": 3,  # sw4rm.constants.FULFILLED
    "error_code": 0,
    "note": "completed",
})
record = buffer.get(message_id)
duplicate = buffer.get_by_idempotency_token(token)
pending = buffer.unacked()
recent = buffer.recent(n=50)
outgoing_to_reconcile = buffer.reconcile()
buffer.flush()
```

`payload` and `audit_proof` may be `bytes`. JSON persistence encodes those
canonical byte fields as base64 with an explicit marker and decodes them back
to `bytes` when loading; SQLite applies the same envelope encoding inside its
JSON column. Other envelope fields are preserved as their original JSON
values.

Check the token before starting work, and record the incoming envelope before
performing it. A token lookup returns the record only while it remains inside
`dedup_window_s`; after that window the application must decide whether reuse is
safe. A `message_id` identifies the individual transmission and should not be
reused for a retry.

`reconcile()` returns unacknowledged outgoing records that may need an
application-specific retry or status check after restart. It does not resend
anything automatically, because the application may need to inspect the
provider's result before repeating an external call.

## Persist completion before releasing delivery

Recording an incoming message is not recording its successful completion. After
work succeeds, update the activity ACK/state and flush the completion record
before calling the router's delivery acknowledgement. On redelivery, check a
previously completed token before repeating work.

Calling a downstream effect and then flushing a token still leaves a crash
interval between those operations. Use an idempotent downstream API or a
transaction joining the effect and completion record when repeated effects are
unacceptable. See [release migration](../release-status.md).

## Worktree state and other local state

Repository bindings are managed by the Worktree service, through the SDK's
`WorktreeClient`; they are not activity-buffer records. A typical client binds
an agent to a repository and worktree, checks status after a restart, and
unbinds when the execution context is no longer valid:

```python title="Fragment: needs worktree_channel"
from sw4rm.clients.worktree import WorktreeClient

worktree = WorktreeClient(worktree_channel)
worktree.bind("agent-1", "repo-main", "wt-feature")
status = worktree.status("agent-1")
print(status.state, status.worktree_id)
worktree.unbind("agent-1")
```

The service owns the binding state and enforces its state machine. Persist
application checkpoints and repository metadata separately; do not assume a
local activity snapshot can reconstruct a remote worktree binding.

## Retention and security

`max_items` bounds the local activity buffer. Choose it from expected message
volume and the time required for reconciliation, then monitor capacity rather
than silently deleting records needed for recovery. The buffer may contain
payloads and identifiers, so restrict file permissions and encrypt sensitive
payloads or the storage volume according to the deployment's security policy.

There is no built-in distributed Redis or PostgreSQL backend in this guide.
When introducing one, implement the persistence backend contract, document its
single-writer and transaction semantics, and test crash boundaries before
calling it production-ready.

## Verification

The Python suite exercises snapshot round trips, write failures, corrupt state,
and recovery behavior. The process-kill tests under `tests/crash_conformance`
exercise selected Python reference-stack failure boundaries. They do not certify
other SDK stores or arbitrary filesystems. The release report records each SDK's
actual test results separately.
