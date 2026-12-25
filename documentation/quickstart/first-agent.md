# 2.2 Your First Agent

An agent needs a Router and a Registry to talk to. The packages contain only the
SDK, so the services come from a checkout of the repository. You need Git, Python
3.11 or later, and Linux. See [supported platforms](installation.md#supported-platforms).

## Start the services

```bash
git clone https://github.com/rahulrajaram/sw4rm.git
cd sw4rm
python3 --version  # 3.11 or later
python3 -m venv venv
. venv/bin/activate
pip install -e ".[dev]"
python scripts/smoke_protos.py
cd sdks/py_sdk/reference-services
bash start_services.sh --local
```

`master` is the development version. If you installed a released package, check
out the tag of the same version first. `sw4rm-doctor --version` prints yours:

```bash
git checkout py-vX.Y.Z
```

Know this before you send anything that matters:

- **Every agent gets every message,** except the one that sent it. There is no
  private message. Only an ACK goes to one agent: the producer of the message it names.
- **Nobody checks who an agent is.** Any program that reaches the ports can use
  any agent ID, and read or send messages in its name.

The services listen only on this machine, at 127.0.0.1, unless you set
`REFERENCE_BIND_HOST`. So run them only on a machine and network that you trust.

## Receive and acknowledge

Run this consumer before sending a message:

```python title="Runs until stopped"
import grpc
from sw4rm.clients.registry import RegistryClient
from sw4rm.clients.router import RouterClient

agent_id = "example-consumer"
registry = RegistryClient(grpc.insecure_channel("localhost:50052"))
router = RouterClient(grpc.insecure_channel("localhost:50051"))
answer = registry.register({"agent_id": agent_id, "name": "Example consumer",
                            "capabilities": ["display"]})
if not answer.accepted:
    raise SystemExit(f"The registry refused the agent: {answer.reason}")

for item in router.stream_incoming(agent_id):
    # Printing is the work in this example. An interrupted delivery may print twice.
    print(item.msg.message_id, item.msg.payload)
    ack = router.ack_delivery(agent_id, item.seq, item.msg.message_id)
    if not ack.recorded:
        print("Delivery was already released or is no longer in flight")
```

`item.seq` identifies router delivery storage; it is not the envelope's sequence
number. A failed handler should leave the item unacknowledged so it can be retried.
Use a permanent-failure acknowledgement only when deliberately abandoning work.

```mermaid
sequenceDiagram
    autonumber
    participant P as Producer
    participant R as Router
    participant A as Your agent
    P->>R: SendMessage
    R->>A: StreamItem (seq)
    note over A: handler runs (prints)
    alt crash before ack_delivery
        note over R: pending row retained<br/>until lease expiry or reconnect
        R->>A: StreamItem (seq) — delivered again
    end
    A->>R: ack_delivery (agent_id, seq, message_id)
    R-->>A: recorded=true — delivery released
```

## Send a message

In another process:

```python
import grpc
from sw4rm import constants as C
from sw4rm.envelope import build_envelope
from sw4rm.clients.router import RouterClient

router = RouterClient(grpc.insecure_channel("localhost:50051"))
envelope = build_envelope(producer_id="example-producer", message_type=C.DATA,
                          content_type="text/plain", payload=b"hello")
response = router.send_message(envelope)
print(response.accepted, response.reason)
```

`True` means that the router stored the message for at least one other agent that
it knows. It does not mean that your consumer was among them, or that any work was
done. The reference Scheduler is an agent too, so with the full stack you see
`True` even if no consumer has ever connected. A consumer that connects for the
first time does not get earlier messages, so start it first.

## Send to one agent

The router ignores the payload, so agree on a field for the recipient. The SDK's
own payloads use `to`. An agent must skip a message for somebody else, and still
acknowledge it, or the router keeps sending it again:

```python
import json

def is_for(agent_id: str, payload: bytes) -> bool:
    """True unless the payload names another agent."""
    try:
        message = json.loads(payload)
    except ValueError:
        return True
    return not isinstance(message, dict) or message.get("to", agent_id) == agent_id

assert is_for("example-consumer", b'{"to": "example-consumer"}')
assert not is_for("example-consumer", b'{"to": "somebody-else"}')
assert is_for("example-consumer", b"hello")
```

In the consumer's loop:

```python title="Fragment: needs agent_id, is_for, router"
for item in router.stream_incoming(agent_id):
    if is_for(agent_id, item.msg.payload):
        print(item.msg.payload)
    router.ack_delivery(agent_id, item.seq, item.msg.message_id)
```

## Ask and wait for an answer

A reply is an ordinary message with the `correlation_id` of the request. This
complete program runs both agents, asks two questions at once, and matches each
answer to its question. It gives up after ten seconds, because the other agent may
be gone:

```python
import json
import threading
import time
import uuid

import grpc
from sw4rm import constants as C
from sw4rm.clients.router import RouterClient
from sw4rm.envelope import build_envelope

router = RouterClient(grpc.insecure_channel("localhost:50051"))
run = uuid.uuid4().hex[:8]  # A fresh pair of agents for each run.
asker, worker = f"asker-{run}", f"worker-{run}"


def send(sender, message, correlation_id):
    sent = router.send_message(build_envelope(
        producer_id=sender, message_type=C.DATA, content_type="application/json",
        payload=json.dumps(message).encode(), correlation_id=correlation_id))
    if not sent.accepted:
        raise RuntimeError(sent.reason)


def messages_for(agent_id):
    for item in router.stream_incoming(agent_id):
        message = json.loads(item.msg.payload) if item.msg.content_type == "application/json" else {}
        if message.get("to") == agent_id:
            yield item.msg.correlation_id, message
        router.ack_delivery(agent_id, item.seq, item.msg.message_id)


def work():
    for correlation_id, request in messages_for(worker):
        if request["number"] < 0:
            answer = {"to": request["from"], "status": "failed", "error": "negative number"}
        else:
            answer = {"to": request["from"], "status": "ok", "result": request["number"] ** 2}
        send(worker, answer, correlation_id)


answers = {}


def collect():
    for correlation_id, answer in messages_for(asker):
        answers[correlation_id] = answer


for loop in (work, collect):
    threading.Thread(target=loop, daemon=True).start()
time.sleep(2)  # Let both agents connect.

questions = {str(uuid.uuid4()): number for number in (7, -1)}
for correlation_id, number in questions.items():
    send(asker, {"to": worker, "from": asker, "number": number}, correlation_id)

deadline = time.monotonic() + 10
while len(answers) < len(questions) and time.monotonic() < deadline:
    time.sleep(0.1)
for correlation_id, number in questions.items():
    print(number, answers.get(correlation_id, {"status": "no answer in time"}))
if len(answers) < len(questions):
    raise SystemExit("The worker did not answer every question.")
assert answers[next(iter(questions))]["result"] == 49
```

"No answer in time" does not tell you whether the work was done. Before you ask
again, give the request an `idempotency_token` that the worker recognizes.

## Add real work

Replace printing with a bounded handler. If recovery must suppress already
completed work, use an idempotency token and a persistent completion record;
flush it before acknowledging delivery. If an external effect succeeds before
that record is persisted, a crash can still cause the effect to repeat.
Use a downstream idempotency key or an effect/completion transaction when needed.

See [activity-buffer persistence](persistence.md),
[delivery migration](../release-status.md), and
[the router API](../clients/router.md). Application ACK envelopes report progress
separately from the delivery acknowledgement shown here.

## A complete handler skeleton

The small loop below shows the boundaries that matter when turning the example
into an application. It records an incoming envelope before work, uses the
stable idempotency token when one is supplied, and releases the Router row only
after the handler has reached its chosen completion point. The activity buffer
is an application aid; it does not make an external database or API call
atomic with the acknowledgement.

```python title="Runs until stopped"
import grpc
from pathlib import Path

from sw4rm import constants as C
from sw4rm.activity_buffer import PersistentActivityBuffer
from sw4rm.clients.registry import RegistryClient
from sw4rm.clients.router import RouterClient
from sw4rm.persistence import JSONFilePersistence

agent_id = "example-consumer"
state_dir = Path(".sw4rm-state")
state_dir.mkdir(parents=True, exist_ok=True)
buffer = PersistentActivityBuffer(
    persistence=JSONFilePersistence(str(state_dir / "activity.json")),
    dedup_window_s=3600,
)
registry = RegistryClient(grpc.insecure_channel("localhost:50052"))
router = RouterClient(grpc.insecure_channel("localhost:50051"))
answer = registry.register({
    "agent_id": agent_id,
    "name": "Example consumer",
    "description": "A bounded quickstart consumer",
    "capabilities": ["display"],
})
if not answer.accepted:
    raise SystemExit(f"The registry refused the agent: {answer.reason}")

for item in router.stream_incoming(agent_id):
    envelope = item.msg
    # Convert the generated message to the dict shape used by the buffer.
    record = {field: getattr(envelope, field) for field in (
        "message_id", "producer_id", "correlation_id", "idempotency_token",
        "message_type", "content_type", "content_length", "payload",
    ) if hasattr(envelope, field)}
    token = record.get("idempotency_token", "")
    existing = buffer.get_by_idempotency_token(token) if token else None
    if existing and existing.ack_stage == C.FULFILLED:
        router.ack_delivery(agent_id, item.seq, envelope.message_id)
        continue
    buffer.record_incoming(record)
    buffer.flush()  # Retain the receipt before the handler runs.
    print(envelope.payload)
    buffer.ack({
        "ack_for_message_id": envelope.message_id,
        "ack_stage": C.FULFILLED,
        "error_code": C.ERROR_CODE_UNSPECIFIED,
    })
    buffer.flush()
    router.ack_delivery(agent_id, item.seq, envelope.message_id)
```

The generated protobuf uses integer enum values; use the constants exported by
`sw4rm.constants` rather than guessing numbers. If processing fails, leave the
delivery unacknowledged so the Router can redeliver it. If the input is
permanently invalid and will never succeed, retain the reason for operators
before acknowledging with `permanent_failure=True`.

## Sending a correlated response

`build_envelope` is the safest starting point for an outgoing message because
it fills the required identity and content metadata. Keep the request's
`correlation_id` when the response belongs to that request and give retries a
stable `idempotency_token`. This fragment belongs inside the handler above and
uses its `envelope`, `agent_id`, and `router`:

```python title="Fragment: needs agent_id, envelope, router"
from sw4rm import constants as C
from sw4rm.envelope import build_envelope

# Derive this from the incoming logical operation, not a fixed global token.
request_key = envelope.idempotency_token or envelope.message_id
reply = build_envelope(
    producer_id=agent_id,
    message_type=C.DATA,
    content_type="text/plain",
    payload=b"processed",
    correlation_id=envelope.correlation_id,
    idempotency_token=f"reply:{agent_id}:{request_key}",
)
sent = router.send_message(reply)
if not sent.accepted:
    raise RuntimeError(sent.reason)
```

The exact destination and routing profile depend on the deployed reference
service. Confirm the generated RPC contract and the [Router client reference](../clients/router.md)
before treating an accepted send as proof that another agent completed work.
If the request has no stable token, an application retry with a new message ID
cannot be recognized as the same operation by this fallback key. Supply a
logical request ID for that case. For reliable replies, persist the reply as an
outgoing intent before marking the input complete, and reconcile unsent replies
on restart; this fragment alone is not a durable request/response runtime.

## Troubleshooting the first run

- `Protobuf stubs not generated`: run `make protos` from the repository root.
- `UNAVAILABLE` or connection refused: start the Router and Registry on ports
  50051 and 50052, or update the channel addresses.
- No delivery arrives: ensure the consumer is registered with the exact
  `agent_id` used by the stream and that the sender's envelope matches the
  configured routing profile.
- A message appears twice: this is expected when a process dies before
  `ack_delivery`; use the idempotency token and persisted completion state.
- `accepted` is `False`: read `reason`. The router knows no other agent, or their
  queues are full.
- State will not load: inspect the persistence error and restore the snapshot;
  only opt into `load_failure_mode="empty"` when losing recovery history is
  acceptable.
