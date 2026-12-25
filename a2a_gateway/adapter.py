"""A2A-to-SW4RM adapter — maps A2A operations to SW4RM service calls.

This module implements the core translation between A2A protocol
concepts (Tasks, Messages, Parts) and SW4RM concepts (Envelopes,
Scheduler Tasks, Registry Agents).

Mapping:
    A2A SendMessage   → SW4RM Router.SendMessage + Scheduler.SubmitTask
    A2A GetTask       → the gateway's own task store, updated by agents' ACKs
    A2A CancelTask    → SW4RM Scheduler.RequestPreemption
    A2A GetAgentCard  → a card built by the gateway; the Registry is not queried
"""

import base64
import json
import logging
import os
import sqlite3
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import grpc

from sw4rm import constants as C
from sw4rm.envelope import build_envelope
from sw4rm.protos import common_pb2

from a2a_gateway.agent_card import (
    DEFAULT_GATEWAY_URL,
    agent_descriptor_to_card,
    make_gateway_card,
)
from a2a_gateway.inbox import AppAck, parse_ack

logger = logging.getLogger("a2a-gateway")

# Limit for what an agent may attach to one task.
MAX_ARTIFACT_BYTES = 4 * 1024 * 1024


# --- A2A TaskState enum (string form) ---

class TaskState:
    SUBMITTED = "submitted"
    WORKING = "working"
    INPUT_REQUIRED = "input_required"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"
    REJECTED = "rejected"

    FINAL = frozenset({COMPLETED, FAILED, CANCELED, REJECTED})


class TaskStoreFull(RuntimeError):
    """There is no room, and only unfinished tasks are left."""


def _now() -> str:
    text = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    return text.replace("+00:00", "Z")


def _age(timestamp: str) -> float:
    then = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - then).total_seconds()


# --- Task Store (in-memory for MVP) ---

class TaskStore:
    """In-memory store mapping A2A task IDs to SW4RM state.

    When it is full, the oldest finished tasks make room. Unfinished ones are
    never dropped. Stored tasks are replaced, not changed, so a returned task
    stays as it is while other threads update the store.
    """

    def __init__(self, max_tasks: int = 10_000, max_bytes: int = 64 * 1024 * 1024):
        self._tasks: dict[str, dict[str, Any]] = {}
        self._sizes: dict[str, int] = {}
        self._bytes = 0
        self._max_tasks = max_tasks
        self._max_bytes = max_bytes
        self._lock = threading.RLock()

    def _make_room(self, size: int, task_id: str | None = None) -> None:
        """Drop finished tasks, oldest first, until ``size`` more bytes fit.

        They are for ``task_id`` or, without it, for a new task.
        """
        max_tasks = self._max_tasks - (task_id is None)

        def fits() -> bool:
            return len(self._tasks) <= max_tasks and self._bytes + size <= self._max_bytes

        if fits():
            return
        finished = [i for i, t in self._tasks.items()
                    if t["status"]["state"] in TaskState.FINAL and i != task_id]
        # Drop nothing if even that would not help.
        if (len(self._tasks) - len(finished) > max_tasks
                or self._bytes - sum(self._sizes[i] for i in finished) + size > self._max_bytes):
            raise TaskStoreFull("the gateway has too many unfinished tasks")
        for old in finished:
            del self._tasks[old]
            self._bytes -= self._sizes.pop(old)
            if fits():
                return

    def create_task(
        self,
        target_agent_id: str,
        message: dict[str, Any],
        context_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a new A2A task backed by SW4RM operations."""
        task = _new_task(target_agent_id, message, context_id)
        size = len(json.dumps(task))
        with self._lock:
            self._make_room(size)
            self._tasks[task["id"]] = task
            self._sizes[task["id"]] = size
            self._bytes += size
        return task

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        return self._tasks.get(task_id)

    def _replace(self, task_id: str, change) -> dict[str, Any] | None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return None
            self._tasks[task_id] = task = {**task, **change(task)}
            size = len(json.dumps(task))
            self._bytes += size - self._sizes[task_id]
            self._sizes[task_id] = size
            return task

    def update_state(
        self,
        task_id: str,
        state: str,
        message: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        return self._replace(task_id, lambda _: {
            "status": {"state": state, "timestamp": _now(), "message": message},
        })

    def add_artifact(
        self,
        task_id: str,
        artifact: dict[str, Any],
    ) -> dict[str, Any] | None:
        with self._lock:
            if task_id not in self._tasks:
                return None
            self._make_room(len(json.dumps(artifact)), task_id)
            return self._replace(task_id, lambda task: {"artifacts": [*task["artifacts"], artifact]})

    def list_tasks(
        self,
        context_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self._lock:
            tasks = list(self._tasks.values())
        if context_id:
            tasks = [t for t in tasks if t["context_id"] == context_id]
        return tasks[:limit]


def _new_task(
    target_agent_id: str,
    message: dict[str, Any],
    context_id: str | None,
) -> dict[str, Any]:
    now = _now()
    return {
        "id": str(uuid.uuid4()),
        "context_id": context_id or str(uuid.uuid4()),
        "target_agent_id": target_agent_id,
        "status": {"state": TaskState.SUBMITTED, "timestamp": now, "message": None},
        "artifacts": [],
        "history": [message],
        "metadata": {"sw4rm.target_agent": target_agent_id, "sw4rm.created_at": now},
    }


# --- SQLite Task Store ---

def _loads_json(value: str | None) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return None


def _dumps_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


class SqliteTaskStore:
    """SQLite-backed store mapping A2A task IDs to SW4RM state.

    Drop-in replacement for TaskStore with persistence across restarts.
    Uses WAL mode and busy_timeout for concurrent access. It keeps every task,
    so the file grows until its owner deletes old rows. A new file can be read
    by its owner only, because it holds the messages.
    """

    def __init__(self, db_path: str = "a2a_tasks.db"):
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600))
        con = self._connect()
        try:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    context_id TEXT NOT NULL,
                    target_agent_id TEXT NOT NULL,
                    status_state TEXT NOT NULL,
                    status_timestamp TEXT NOT NULL,
                    status_message_json TEXT,
                    artifacts_json TEXT NOT NULL DEFAULT '[]',
                    history_json TEXT NOT NULL DEFAULT '[]',
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            con.commit()
        finally:
            con.close()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self._path))
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("PRAGMA synchronous=FULL;")
        con.execute("PRAGMA busy_timeout=5000;")
        return con

    def _row_to_task(self, row: tuple) -> dict[str, Any]:
        (
            task_id, context_id, target_agent_id,
            status_state, status_timestamp, status_message_json,
            artifacts_json, history_json, metadata_json,
        ) = row
        return {
            "id": task_id,
            "context_id": context_id,
            "target_agent_id": target_agent_id,
            "status": {
                "state": status_state,
                "timestamp": status_timestamp,
                "message": _loads_json(status_message_json),
            },
            "artifacts": json.loads(artifacts_json) if artifacts_json else [],
            "history": json.loads(history_json) if history_json else [],
            "metadata": json.loads(metadata_json) if metadata_json else {},
        }

    def create_task(
        self,
        target_agent_id: str,
        message: dict[str, Any],
        context_id: str | None = None,
    ) -> dict[str, Any]:
        task = _new_task(target_agent_id, message, context_id)
        con = self._connect()
        try:
            con.execute(
                """
                INSERT INTO tasks (
                    id, context_id, target_agent_id,
                    status_state, status_timestamp, status_message_json,
                    artifacts_json, history_json, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task["id"], task["context_id"], target_agent_id,
                    TaskState.SUBMITTED, task["status"]["timestamp"], None,
                    _dumps_json([]), _dumps_json([message]),
                    _dumps_json(task["metadata"]),
                ),
            )
            con.commit()
        finally:
            con.close()

        return task

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        con = self._connect()
        try:
            row = con.execute(
                "SELECT id, context_id, target_agent_id, status_state, status_timestamp, "
                "status_message_json, artifacts_json, history_json, metadata_json "
                "FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_task(row)
        finally:
            con.close()

    def update_state(
        self,
        task_id: str,
        state: str,
        message: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        now = _now()
        msg_json = _dumps_json(message) if message else None
        con = self._connect()
        try:
            cur = con.execute(
                "UPDATE tasks SET status_state = ?, status_timestamp = ?, "
                "status_message_json = ? WHERE id = ?",
                (state, now, msg_json, task_id),
            )
            con.commit()
            if cur.rowcount == 0:
                return None
        finally:
            con.close()
        return self.get_task(task_id)

    def add_artifact(
        self,
        task_id: str,
        artifact: dict[str, Any],
    ) -> dict[str, Any] | None:
        con = self._connect()
        try:
            row = con.execute(
                "SELECT artifacts_json FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            if row is None:
                return None
            artifacts = json.loads(row[0]) if row[0] else []
            artifacts.append(artifact)
            con.execute(
                "UPDATE tasks SET artifacts_json = ? WHERE id = ?",
                (_dumps_json(artifacts), task_id),
            )
            con.commit()
        finally:
            con.close()
        return self.get_task(task_id)

    def list_tasks(
        self,
        context_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        con = self._connect()
        try:
            if context_id:
                rows = con.execute(
                    "SELECT id, context_id, target_agent_id, status_state, status_timestamp, "
                    "status_message_json, artifacts_json, history_json, metadata_json "
                    "FROM tasks WHERE context_id = ? LIMIT ?",
                    (context_id, limit),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT id, context_id, target_agent_id, status_state, status_timestamp, "
                    "status_message_json, artifacts_json, history_json, metadata_json "
                    "FROM tasks LIMIT ?",
                    (limit,),
                ).fetchall()
            return [self._row_to_task(r) for r in rows]
        finally:
            con.close()


# --- Message <-> Envelope Translation ---

def a2a_message_to_sw4rm_envelope(
    message: dict[str, Any],
    target_agent_id: str,
    task_id: str,
    producer_id: str = "a2a-gateway",
) -> dict[str, Any]:
    """Convert an A2A Message to a SW4RM Envelope dict.

    A2A Messages contain Parts (text, file, data). We serialize
    the parts list as JSON in the envelope payload.

    An Envelope has no destination field, and the reference routers send a data
    message to all known agents except the producer. The payload therefore names
    the target in `to`, as scheduler commands do, and agents must ignore
    messages addressed to another agent.

    Args:
        message: A2A Message dict with role, parts, etc.
        target_agent_id: The SW4RM agent_id that should act on the message.
        task_id: The A2A task ID for correlation.
        producer_id: Server-derived producer identity for the envelope.
            Callers cannot set this; the gateway derives it from the
            authenticated caller, never from message metadata.

    Returns:
        SW4RM Envelope dict ready for RouterClient.send_message(). Its message
        ID is the task ID: a task is sent once, and ACKs name the message ID.
    """
    # SECURITY: producer identity is server-derived. Caller-supplied
    # `sw4rm.sender` metadata is deliberately ignored: an unauthenticated
    # A2A caller must not be able to choose the SW4RM producer identity.
    sender = producer_id

    # Serialize parts as JSON payload
    parts = message.get("parts") or []
    payload_dict = {
        "to": target_agent_id,
        "a2a_task_id": task_id,
        "role": message.get("role") or "user",
        "parts": parts,
        "message_id": message.get("message_id") or str(uuid.uuid4()),
    }
    payload_bytes = json.dumps(payload_dict).encode("utf-8")

    envelope = build_envelope(
        producer_id=sender,
        message_type=C.DATA,
        content_type="application/json",
        payload=payload_bytes,
        correlation_id=task_id,
        # One task is one logical operation, however often it is delivered.
        idempotency_token=task_id,
    )
    envelope["message_id"] = task_id
    return envelope


def sw4rm_envelope_to_a2a_message(
    envelope: dict[str, Any],
) -> dict[str, Any]:
    """Convert a SW4RM Envelope dict to an A2A Message dict.

    Args:
        envelope: SW4RM Envelope dict from StreamIncoming.

    Returns:
        A2A Message dict.
    """
    payload = envelope.get("payload", b"")

    try:
        text = payload.decode("utf-8") if isinstance(payload, bytes) else str(payload)
    except UnicodeDecodeError:  # Bytes in JSON are Base64.
        parts = [{"file": {
            "bytes": base64.b64encode(payload).decode("ascii"),
            "mime_type": envelope.get("content_type") or "application/octet-stream",
        }}]
    else:
        try:
            content = json.loads(text)
        except (ValueError, RecursionError):
            content = None
        parts = content.get("parts") if isinstance(content, dict) else None
        if not isinstance(parts, list) or not parts or not all(
            isinstance(part, dict) for part in parts
        ):
            parts = [{"text": {"text": text}}]

    return {
        "role": "agent",
        "parts": parts,
        "message_id": envelope.get("message_id", str(uuid.uuid4())),
        "task_id": envelope.get("correlation_id"),
        "metadata": {
            "sw4rm.producer_id": envelope.get("producer_id", ""),
            "sw4rm.message_type": str(envelope.get("message_type", 0)),
        },
    }


# --- SW4RM AgentState → A2A TaskState ---

# Maps SW4RM AgentState enum values to A2A TaskState
_AGENT_STATE_TO_TASK_STATE = {
    0: TaskState.SUBMITTED,    # UNSPECIFIED
    1: TaskState.SUBMITTED,    # INITIALIZING
    2: TaskState.WORKING,      # RUNNABLE
    3: TaskState.WORKING,      # SCHEDULED
    4: TaskState.WORKING,      # RUNNING
    5: TaskState.INPUT_REQUIRED,  # WAITING
    6: TaskState.INPUT_REQUIRED,  # WAITING_RESOURCES
    7: TaskState.WORKING,      # SUSPENDED
    8: TaskState.WORKING,      # RESUMED
    9: TaskState.COMPLETED,    # COMPLETED
    10: TaskState.FAILED,      # FAILED_STATE
    11: TaskState.CANCELED,    # SHUTTING_DOWN
    12: TaskState.WORKING,     # RECOVERING
}


def sw4rm_agent_state_to_a2a_task_state(agent_state: int) -> str:
    """Map a SW4RM AgentState enum value to an A2A TaskState string."""
    return _AGENT_STATE_TO_TASK_STATE.get(agent_state, TaskState.WORKING)


# SW4RM ACK stage → A2A TaskState
_ACK_STAGE_TO_TASK_STATE = {
    common_pb2.RECEIVED: TaskState.WORKING,
    common_pb2.READ: TaskState.WORKING,
    common_pb2.FULFILLED: TaskState.COMPLETED,
    common_pb2.REJECTED: TaskState.REJECTED,
    common_pb2.FAILED: TaskState.FAILED,
    common_pb2.TIMED_OUT: TaskState.FAILED,
}


def ack_to_task_state(ack: AppAck) -> str:
    # A preempted SW4RM task ends as FAILED with this code (spec section 7.2).
    if ack.stage == common_pb2.FAILED and ack.error_code == common_pb2.FORCED_PREEMPTION:
        return TaskState.CANCELED
    return _ACK_STAGE_TO_TASK_STATE[ack.stage]


def _ack_text(ack: AppAck) -> str:
    if ack.note:
        return ack.note
    if ack.error_code:
        return f"error code {common_pb2.ErrorCode.Name(ack.error_code)}"
    if ack.stage == common_pb2.TIMED_OUT:
        return "The agent reported a timeout"
    return ""


def printable(value: Any, limit: int = 500) -> str:
    """Text from outside as one bounded line, so it cannot forge log lines."""
    return "".join(c if c.isprintable() else " " for c in str(value)[:limit])


def _status_code(error: Exception) -> grpc.StatusCode | None:
    """The gRPC status of a failed call. The SDK's errors have it too."""
    return error.code() if callable(getattr(error, "code", None)) else None


def _rpc_problem(error: Exception) -> str:
    if _status_code(error) is not None:
        return printable(f"{error.code().name}: {error.details()}")
    return printable(error)


def _status_message(text: str) -> dict[str, Any]:
    return {"role": "agent", "parts": [{"text": {"text": text}}]}


# --- Adapter Class ---

class A2AToSW4RMAdapter:
    """Stateful adapter bridging A2A protocol to SW4RM services.

    This adapter holds references to SW4RM clients (Registry, Router,
    Scheduler) and translates A2A operations into SW4RM calls.

    Usage:
        adapter = A2AToSW4RMAdapter(registry, router, scheduler)
        task = adapter.send_message(a2a_message, target_agent="my-agent")
        status = adapter.get_task(task["id"])
    """

    def __init__(
        self,
        registry_client=None,
        router_client=None,
        scheduler_client=None,
        gateway_url: str = DEFAULT_GATEWAY_URL,
        task_store=None,
        ack_timeout: float = 10.0,
        task_timeout: float = 300.0,
    ):
        """``ack_timeout`` is the wait for the target's first ACK (RECEIVED),
        ``task_timeout`` the wait for its final one, both in seconds from the
        creation of the task.
        """
        self.registry = registry_client
        self.router = router_client
        self.scheduler = scheduler_client
        self.gateway_url = gateway_url
        self.task_store = task_store or TaskStore()
        self.ack_timeout = ack_timeout
        self.task_timeout = max(ack_timeout, task_timeout)
        # Set by the server. Without it no ACK arrives.
        self.inbox = None
        # Makes each read of a task and the update that follows one step.
        self._lock = threading.RLock()

    def get_agent_card(
        self,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        """Get A2A Agent Card for a specific agent or the gateway.

        If agent_id is provided, returns a card for that specific
        SW4RM agent. Otherwise returns the gateway's own card.
        """
        if agent_id is None:
            # Return gateway card (optionally with registered agents)
            return make_gateway_card(
                gateway_url=self.gateway_url,
            )

        # Build card from SW4RM agent descriptor
        # In a real implementation, this would query the Registry
        descriptor = {
            "agent_id": agent_id,
            "name": agent_id,
            "capabilities": [],
        }
        return agent_descriptor_to_card(descriptor, self.gateway_url)

    def send_message(
        self,
        message: dict[str, Any],
        target_agent_id: str,
        context_id: str | None = None,
        producer_id: str = "a2a-gateway",
    ) -> dict[str, Any]:
        """Handle A2A SendMessage — create task + route to SW4RM agent.

        1. Creates an A2A Task in the task store
        2. Converts the A2A Message to a SW4RM Envelope
        3. Sends via SW4RM Router
        4. If the router accepted it, records it with the Scheduler

        SUBMITTED means the router queued the message for at least one agent.
        The target's ACKs change the state later; see handle_envelope.

        Args:
            message: A2A Message dict.
            target_agent_id: SW4RM agent that should act on the message.
            context_id: Optional context for grouping related tasks.
            producer_id: Server-derived producer identity (never taken
                from caller-supplied message metadata).

        Returns:
            A2A Task dict. Its status is FAILED if the message was not queued.

        Raises:
            TaskStoreFull: If there is no room for another task.
        """
        def create():
            return self.task_store.create_task(
                target_agent_id=target_agent_id,
                message=message,
                context_id=context_id,
            )

        try:
            task = create()
        except TaskStoreFull:  # Tasks that ran out of time can make room.
            for stored in self.task_store.list_tasks(limit=sys.maxsize):
                self.get_task(stored["id"])
            task = create()
        task_id = task["id"]

        # Convert to SW4RM envelope and send
        envelope = a2a_message_to_sw4rm_envelope(
            message=message,
            target_agent_id=target_agent_id,
            task_id=task_id,
            producer_id=producer_id,
        )

        try:
            if self.inbox:
                self.inbox.wait_subscribed(producer_id)
            if self.router:
                response = self.router.send_message(envelope)
                if not response.accepted:
                    raise RuntimeError(response.reason or "the router rejected the message")
        except Exception as e:
            problem = _rpc_problem(e)
            if _status_code(e) is grpc.StatusCode.DEADLINE_EXCEEDED:
                problem += " (the router may still have queued the message)"
            logger.warning("Task %s was not routed: %s", task_id, problem)
            return self._advance(task_id, TaskState.FAILED, f"Routing failed: {problem}")

        # Optionally submit to scheduler for priority tracking
        if self.scheduler:
            try:
                self.scheduler.submit_task(
                    agent_id=target_agent_id,
                    task_id=task_id,
                    priority=0,
                    params=envelope.get("payload", b""),
                    content_type="application/json",
                )
            except Exception as e:  # Scheduler integration is best-effort
                logger.warning(
                    "Task %s was not recorded by the scheduler: %s", task_id, _rpc_problem(e))

        return self.get_task(task_id)

    def _advance(self, task_id: str, state: str, text: str = "") -> dict[str, Any] | None:
        """Move a task on. A finished one never changes, and WORKING stays."""
        with self._lock:
            task = self.task_store.get_task(task_id)
            if task is None:
                return None
            current = task["status"]
            if current["state"] in TaskState.FINAL:
                logger.info("Task %s is already %s since %s; a late %s was ignored",
                            task_id, current["state"], current["timestamp"], state)
                return task
            # An older text can be wrong once the task is finished.
            message = None if state in TaskState.FINAL else current["message"]
            if text:
                message = _status_message(text)
            return self.task_store.update_state(task_id, state, message=message)

    def handle_envelope(self, envelope: Any) -> None:
        """Apply an ACK or a reply that an agent sent to the gateway.

        Only the target of a task can change it. Everything else is ignored:
        the router also sends the gateway messages between other agents.
        """
        ack = None
        if envelope.message_type == common_pb2.ACKNOWLEDGEMENT:
            ack = parse_ack(envelope)
            if ack is None:
                logger.warning("Ignored an unreadable ACK from %s", printable(envelope.producer_id))
                return
        task_id = ack.message_id if ack else envelope.correlation_id
        task = self.get_task(task_id)
        if task is None:
            return
        if envelope.producer_id != task["target_agent_id"]:
            logger.warning("Ignored a message about task %s from %s, which is not its target",
                           task_id, printable(envelope.producer_id))
        elif ack:
            self._advance(task_id, ack_to_task_state(ack), _ack_text(ack))
        else:
            self._attach(task_id, envelope)

    def _attach(self, task_id: str, envelope: Any) -> None:
        reply = sw4rm_envelope_to_a2a_message({
            "producer_id": envelope.producer_id,
            "message_id": envelope.message_id,
            "message_type": envelope.message_type,
            "content_type": envelope.content_type,
            "payload": bytes(envelope.payload),
        })
        artifact = {"artifact_id": reply["message_id"], "name": "reply",
                    "parts": reply["parts"], "metadata": reply["metadata"]}
        with self._lock:
            task = self.task_store.get_task(task_id)
            if task is None:
                return  # A finished task that made room for another one.
            artifacts = task["artifacts"]
            if any(old["artifact_id"] == artifact["artifact_id"] for old in artifacts):
                return  # Delivered again.
            if len(json.dumps([*artifacts, artifact])) > MAX_ARTIFACT_BYTES:
                logger.warning("Task %s has too many replies; one was dropped", task_id)
                return
            try:
                self.task_store.add_artifact(task_id, artifact)
            except TaskStoreFull:
                logger.warning("No room for a reply to task %s; it was dropped", task_id)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        """Handle A2A GetTask — return the gateway's record of the task.

        A task whose target did not answer in time is FAILED from then on.
        """
        with self._lock:
            task = self.task_store.get_task(task_id)
            if task is None or task["status"]["state"] in TaskState.FINAL:
                return task
            received = task["status"]["state"] != TaskState.SUBMITTED
            timeout = self.task_timeout if received else self.ack_timeout
            if _age(task["metadata"]["sw4rm.created_at"]) <= timeout:
                return task
            target = printable(task["target_agent_id"])
            return self._advance(task_id, TaskState.FAILED, (
                f"Timed out: {target} received the message but sent no final ACK "
                f"within {timeout:g} s" if received else
                f"Timed out: {target} did not acknowledge the message within {timeout:g} s. "
                "It may still receive it"
            ))

    def cancel_task(self, task_id: str) -> dict[str, Any] | None:
        """Handle A2A CancelTask — preempt via SW4RM Scheduler.

        This is a request. The state becomes CANCELED only when the agent
        reports that it stopped; until then the status message says what
        happened to the request. Finished tasks are returned as they are.
        """
        task = self.get_task(task_id)
        if task is None or task["status"]["state"] in TaskState.FINAL:
            return task

        if self.scheduler is None:
            text = "Cancel failed: the gateway has no scheduler"
        else:
            try:
                response = self.scheduler.request_preemption(
                    agent_id=task["target_agent_id"],
                    task_id=task_id,
                    reason="A2A CancelTask request",
                )
                text = (
                    "Cancellation requested; the agent has not confirmed it" if response.enqueued
                    else "Cancel failed: the scheduler does not know this task"
                )
            except Exception as e:
                text = f"Cancel failed: {_rpc_problem(e)}"
        logger.info("Task %s: %s", task_id, text)
        with self._lock:
            task = self.get_task(task_id)
            if task is None or task["status"]["state"] in TaskState.FINAL:
                return task
            return self._advance(task_id, task["status"]["state"], text)
