# Error Handling Patterns

This guide provides client-specific error handling patterns for SW4RM SDK clients. Each pattern addresses common failure modes and provides robust recovery strategies.

## Universal Pattern: Protobuf Stub Validation

All SW4RM clients require generated protobuf stubs. If stubs are missing, clients raise `RuntimeError`:

```python title="Fragment: needs channel, envelope"
from sw4rm.clients import RouterClient
import sys

try:
    answer = RouterClient(channel).send_message(envelope)
    if not answer.accepted:
        print("The router refused the message:", answer.reason)
except RuntimeError as e:
    if "Protobuf stubs not generated" in str(e):
        print("Error: Protobuf stubs not generated")
        print("Run: make protos")
        print("Or: python -m grpc_tools.protoc ...")
        sys.exit(1)
    raise
```

### Checking Stubs at Startup

```python
import sys

def check_protos_available() -> bool:
    """Check if protobuf stubs are available."""
    try:
        from sw4rm.protos import common_pb2, router_pb2
        return True
    except ImportError:
        return False

if not check_protos_available():
    print("Missing protobuf stubs. Run: make protos")
    sys.exit(1)
```

## Pattern: RPC Error Handling with Retry

gRPC errors require different handling based on the status code:

```python
import random
import time
import uuid

import grpc
from sw4rm import constants as C
from sw4rm.clients.router import RouterClient
from sw4rm.envelope import build_envelope

RETRYABLE = {
    grpc.StatusCode.UNAVAILABLE,
    grpc.StatusCode.DEADLINE_EXCEEDED,
    grpc.StatusCode.RESOURCE_EXHAUSTED,
    grpc.StatusCode.ABORTED,
}


def send_with_retry(router, max_retries: int = 3, base_delay: float = 1.0, **message):
    """Send a message; return the router's answer, which may be a refusal."""
    # The first try may have arrived. The token lets the consumer see that a retry
    # is the same request, and the correlation ID keeps all tries in one flow.
    for name in ("idempotency_token", "correlation_id"):
        message[name] = message.get(name) or str(uuid.uuid4())
    for attempt in range(max_retries + 1):
        try:
            return router.send_message(build_envelope(retry_count=attempt, **message))
        except grpc.RpcError as error:
            if error.code() not in RETRYABLE or attempt == max_retries:
                raise
        delay = base_delay * 2 ** attempt
        time.sleep(delay + random.uniform(0, delay * 0.1))


router = RouterClient(grpc.insecure_channel("localhost:50051"))
answer = send_with_retry(router, producer_id="example-producer", message_type=C.DATA,
                         content_type="text/plain", payload=b"hello")
if not answer.accepted:
    print("The router refused the message:", answer.reason)
```

A refusal is not an exception, so always check `accepted`. Each try is a new message
with its own `message_id`, and carries the same `idempotency_token` and `correlation_id`.

### Status Code Decision Matrix

| Status Code | Retryable | Action |
|-------------|-----------|--------|
| `UNAVAILABLE` | Yes | Retry with backoff |
| `DEADLINE_EXCEEDED` | Yes | Retry, consider longer timeout |
| `RESOURCE_EXHAUSTED` | Yes | Retry with longer backoff |
| `ABORTED` | Yes | Retry with backoff |
| `PERMISSION_DENIED` | No | Check credentials |
| `UNAUTHENTICATED` | No | Re-authenticate |
| `NOT_FOUND` | No | Resource doesn't exist |
| `INVALID_ARGUMENT` | No | Fix request |
| `INTERNAL` | Maybe | Limited retry |

## Pattern: Timeout Handling

Unary calls of the Python clients end after 30 seconds. Set another limit with
`timeout=` in the constructor. `HitlClient` has none unless you set one, and streams
have none, except that the tool policy limits `ToolClient.call_stream`. A call that ends this way raises `sw4rm.exceptions.TimeoutError`. The server
may still have done the work, so check before you repeat it:

```python title="Fragment: needs channel, envelope"
from sw4rm.clients import RouterClient
from sw4rm.exceptions import TimeoutError

router = RouterClient(channel, timeout=5)
try:
    answer = router.send_message(envelope)
    if not answer.accepted:
        print("The router refused the message:", answer.reason)
except TimeoutError as error:
    print(f"{error.operation} gave no answer in {error.timeout_ms} ms")
```

### Simple Timeout Pattern

`NegotiationRoomClient` raises Python's built-in `TimeoutError`:

```python title="Fragment: needs escalate_to_human"
def wait_for_decision(room, artifact_id, timeout_s=30):
    """Wait for negotiation decision with timeout handling."""
    try:
        return room.wait_for_decision(artifact_id, timeout_s=timeout_s)
    except TimeoutError:
        print(f"No decision after {timeout_s} s")

        # Option 1: Extend timeout and retry
        if timeout_s < 120:  # Max 2 minutes
            return wait_for_decision(room, artifact_id, timeout_s * 2)

        # Option 2: Escalate to HITL
        escalate_to_human(artifact_id, "Negotiation timeout")

        # Option 3: Use default decision
        return {"decision": "timeout", "action": "reject"}
```

## Pattern: Validation Errors

Handle validation at client vs. protocol level:

```python
from sw4rm.exceptions import ValidationError

def process_vote(room, vote: dict) -> None:
    """Process a negotiation vote with validation handling."""

    # Client-side validation (ValueError)
    try:
        if not 0 <= vote.get("score", 0) <= 10:
            raise ValueError("Score must be between 0 and 10")

        if not vote.get("critic_id"):
            raise ValueError("critic_id is required")

        room.add_vote(vote)

    except ValueError as e:
        # Client-level validation failure
        print(f"Invalid vote data: {e}")
        return

    except ValidationError as e:
        # Protocol-level validation (server rejected)
        print(f"Server rejected vote: {e.field} - {e.constraint}")

        if e.field == "artifact_id":
            print("Artifact may have expired or been resolved")
        elif e.field == "critic_id":
            print("Critic not registered for this negotiation")
```

### Validation Error Context

| Source | Exception Type | When |
|--------|---------------|------|
| Client-side | `ValueError` | Before network call |
| Protocol-side | `ValidationError` | Server rejected request |

## Pattern: State Transition Errors

Handle agent lifecycle errors gracefully:

```python
from sw4rm.runtime.agent import Agent, AgentState
from sw4rm.exceptions import StateTransitionError

class ResilientAgent(Agent):
    """Agent with graceful state error handling."""

    def safe_schedule(self, task_id: str) -> bool:
        """Attempt to schedule with state awareness."""
        try:
            self.schedule(task_id)
            return True
        except StateTransitionError as e:
            return self._handle_schedule_error(e, task_id)

    def _handle_schedule_error(
        self,
        error: StateTransitionError,
        task_id: str
    ) -> bool:
        """Handle scheduling failure based on current state."""

        if error.current_state == "INITIALIZING":
            # Need to complete initialization first
            self.start()
            return self.safe_schedule(task_id)

        elif error.current_state == "SUSPENDED":
            # Its task is not finished. Resume and finish that first, then call
            # complete() and ready().
            print(f"Agent suspended with task: {self.current_task_id}")
            return False

        elif error.current_state == "RUNNING":
            # Already busy
            print(f"Agent busy with task: {self.current_task_id}")
            return False

        elif error.current_state == "FAILED":
            # Attempt recovery first. Your on_recovery_start has to call
            # complete_recovery(), or the agent stays in RECOVERING.
            self.recover()
            return False  # Caller should retry

        else:
            # Unexpected state
            print(f"Cannot schedule from state: {error.current_state}")
            print(f"Allowed transitions: {error.allowed_transitions}")
            return False
```

## Pattern: Graceful Shutdown

Ensure clean shutdown even when errors occur:

```python title="Fragment: needs my_agent, process, registry, router"
import signal
import sys
from contextlib import contextmanager

@contextmanager
def graceful_agent_lifecycle(agent, registry):
    """Context manager for graceful agent lifecycle."""

    # Track if we successfully registered
    registered = False

    def shutdown_handler(signum, frame):
        nonlocal registered
        if registered:
            try:
                registry.deregister(agent.agent_id, reason="shutdown")
            except Exception:
                pass  # Best effort
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown_handler)
    signal.signal(signal.SIGTERM, shutdown_handler)

    try:
        answer = registry.register(agent.descriptor)
        if not answer.accepted:
            raise RuntimeError(f"The registry refused the agent: {answer.reason}")
        registered = True
        yield agent
    except KeyboardInterrupt:
        pass
    finally:
        if registered:
            try:
                registry.deregister(agent.agent_id, reason="shutdown")
            except Exception:
                pass  # Best effort cleanup

# Usage
with graceful_agent_lifecycle(my_agent, registry) as agent:
    for message in router.stream_incoming(agent.agent_id):
        process(message)
```

### Shutdown with Activity Buffer Flush

```python
import signal
import sys
from sw4rm.persistence import JSONFilePersistence
from sw4rm.activity_buffer import PersistentActivityBuffer

class ProductionAgent:
    """Agent with proper shutdown handling."""

    def __init__(self, agent_id: str, data_dir: str, registry):
        self.agent_id = agent_id
        self.registry = registry  # a RegistryClient
        self.buffer = PersistentActivityBuffer(
            persistence=JSONFilePersistence(f"{data_dir}/activity.json")
        )
        self._setup_shutdown_handlers()

    def _setup_shutdown_handlers(self):
        signal.signal(signal.SIGINT, self._shutdown)
        signal.signal(signal.SIGTERM, self._shutdown)

    def _shutdown(self, signum, frame):
        print("Shutting down gracefully...")

        # Flush activity buffer
        try:
            self.buffer.flush()
            print("Activity buffer flushed")
        except Exception as e:
            print(f"Warning: Buffer flush failed: {e}")

        # Deregister
        try:
            self.registry.deregister(self.agent_id, reason="shutdown")
            print("Agent deregistered")
        except Exception as e:
            print(f"Warning: Deregistration failed: {e}")

        sys.exit(0)
```

## Pattern: Circuit Breaker

Protect against cascading failures:

```mermaid
stateDiagram-v2
    CLOSED --> OPEN: failures meet failure_threshold
    OPEN --> HALF_OPEN: recovery_timeout_s elapsed
    HALF_OPEN --> CLOSED: probe call succeeds
    HALF_OPEN --> OPEN: probe call fails
    note right of CLOSED
        normal operation — requests pass through
    end note
    note right of OPEN
        requests rejected immediately
    end note
```

```python title="Fragment: needs envelope, queue_for_later, router"
from enum import Enum
import time
import grpc

class CircuitState(Enum):
    CLOSED = "closed"      # Normal operation
    OPEN = "open"          # Failing, reject requests
    HALF_OPEN = "half_open"  # Testing if recovered

class CircuitOpen(Exception):
    """The breaker did not make the call."""

class Refused(Exception):
    """The service answered with accepted=False."""

class CircuitBreaker:
    """Circuit breaker for SW4RM client calls. A refusal counts as a failure."""

    def __init__(
        self,
        failure_threshold: int = 5,
        recovery_timeout_s: float = 30.0
    ):
        self.failure_threshold = failure_threshold
        self.recovery_timeout_s = recovery_timeout_s
        self.state = CircuitState.CLOSED
        self.failures = 0
        self.last_failure_time = 0

    def call(self, func, *args, **kwargs):
        """Execute function through circuit breaker."""

        if self.state == CircuitState.OPEN:
            if time.time() - self.last_failure_time > self.recovery_timeout_s:
                self.state = CircuitState.HALF_OPEN
            else:
                raise CircuitOpen("Circuit breaker is OPEN")

        try:
            result = func(*args, **kwargs)
            if not result.accepted:
                raise Refused(result.reason)
            self._record_success()
            return result
        except (grpc.RpcError, Refused):
            self._record_failure()
            raise

    def _record_success(self):
        self.failures = 0
        if self.state == CircuitState.HALF_OPEN:
            self.state = CircuitState.CLOSED

    def _record_failure(self):
        self.failures += 1
        self.last_failure_time = time.time()
        if self.failures >= self.failure_threshold:
            self.state = CircuitState.OPEN


# Usage
router_breaker = CircuitBreaker(failure_threshold=3, recovery_timeout_s=60)

try:
    router_breaker.call(router.send_message, envelope)
except (grpc.RpcError, Refused, CircuitOpen) as error:
    # Not delivered, or not known to be. Keep the message.
    print("Not sent:", error)
    queue_for_later(envelope)
```

## Client Error Summary

| Client | Common Errors | Handling Strategy |
|--------|--------------|-------------------|
| `RouterClient` | `grpc.RpcError` | Retry with backoff, queue on failure |
| `RegistryClient` | `grpc.RpcError` | Validate before send, cache discovery |
| `SchedulerClient` | `grpc.RpcError` | Check policies, handle rejection |
| `NegotiationRoomClient` | `ValueError`, `TimeoutError` | Validate votes, set appropriate timeout |
| `WorkflowClient` | `CycleDetectedError`, `WorkflowBuilderError` | Validate DAG structure before execution |
| `ToolClient` | `grpc.RpcError` | Timeout handling, fallback tools |

## Best Practices

1. **Always handle stub errors at startup** - Check proto availability before creating clients

2. **Use specific exception types** - Catch specific errors before SW4RMError for appropriate handling

3. **Implement retry with backoff** - Use exponential backoff for transient errors

4. **Log error context** - Use `to_dict()` for structured logging

5. **Graceful degradation** - Have fallback strategies for critical paths

6. **Clean shutdown** - Always flush buffers and deregister on exit

7. **Circuit breakers for resilience** - Prevent cascading failures in distributed scenarios

## Dead Letter Queue (DLQ)

A DLQ is a router-side facility, not a client-side error-handling pattern. Spec
§21.1 says when a router moves a message there, what each entry holds, and what
operators can do with it.

The reference routers have no DLQ: no service, no operator tool and no
`RouterClient` method. A permanent-failure acknowledgement discards the
delivery. If you need to inspect failed messages, save them in your own storage
before you acknowledge. See [Acknowledgements](../protocol/acks.md#dead-letter-queue).

Applications can report terminal failures to operators by watching the terminal
ACK state (`error_code` plus retry/`ttl_ms` metadata) on outbound messages; see
[Exceptions](./exceptions.md) for how those error codes map to client-side
exceptions.

## See Also

- [Exceptions Reference](exceptions.md) - Complete exception hierarchy
- [State Machines](../architecture/state-machines.md) - Agent state errors
- [Activity Buffer](../protocol/activity-buffer.md) - Message persistence and recovery
