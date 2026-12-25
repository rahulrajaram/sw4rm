from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA synchronous=FULL;")
    con.execute("PRAGMA foreign_keys=ON;")
    con.execute("PRAGMA busy_timeout=5000;")
    return con


@contextmanager
def _transaction(path: Path) -> Iterator[sqlite3.Connection]:
    """One write transaction: it all commits, or none of it does.

    BEGIN IMMEDIATE takes the write lock first, so no other writer can change
    a row between a SELECT and the UPDATE or DELETE that follows it.
    """
    con = _connect(path)
    try:
        con.execute("BEGIN IMMEDIATE")
        try:
            yield con
        except BaseException:
            con.rollback()
            raise
        con.commit()
    finally:
        con.close()


def _loads_json(value: Optional[str]) -> dict:
    if not value:
        return {}
    try:
        payload = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _dumps_json(value: dict) -> str:
    return json.dumps(value, sort_keys=True)


def _to_int(value: object, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_float(value: object, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class RegistryStateStore:
    """Persistence helper for registry service state."""

    def __init__(self, db_path: str):
        self.path = Path(db_path)
        con = _connect(self.path)
        try:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS registry_agents (
                    agent_id TEXT PRIMARY KEY,
                    state_json TEXT NOT NULL,
                    registered_at REAL NOT NULL,
                    last_heartbeat REAL NOT NULL
                );
                """
            )
            con.commit()
        finally:
            con.close()

    def load_agents(self) -> Dict[str, dict]:
        con = _connect(self.path)
        try:
            rows = con.execute(
                "SELECT agent_id, state_json, registered_at, last_heartbeat FROM registry_agents"
            ).fetchall()
            result: Dict[str, dict] = {}
            for agent_id, state_json, registered_at, last_heartbeat in rows:
                record = _loads_json(state_json)
                record["registered_at"] = _to_float(registered_at, 0.0)
                record["last_heartbeat"] = _to_float(last_heartbeat, 0.0)
                result[agent_id] = record
            return result
        finally:
            con.close()

    def save_agent(self, agent_id: str, state: dict, registered_at: float, last_heartbeat: float) -> None:
        con = _connect(self.path)
        try:
            con.execute(
                """
                INSERT INTO registry_agents (agent_id, state_json, registered_at, last_heartbeat)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(agent_id) DO UPDATE SET
                    state_json = excluded.state_json,
                    registered_at = excluded.registered_at,
                    last_heartbeat = excluded.last_heartbeat
                """,
                (agent_id, _dumps_json(state), registered_at, last_heartbeat),
            )
            con.commit()
        finally:
            con.close()

    def delete_agent(self, agent_id: str) -> None:
        con = _connect(self.path)
        try:
            con.execute("DELETE FROM registry_agents WHERE agent_id = ?", (agent_id,))
            con.commit()
        finally:
            con.close()


class RouterStateStore:
    """The router's queues and message log.

    A queued message is one row per recipient. It is `pending` until a stream
    claims it, `in_flight` until the consumer acknowledges it, and then gone.
    Opening a store changes no rows; a starting router calls
    `recover_in_flight` itself.
    """

    def __init__(self, db_path: str):
        self.path = Path(db_path)
        con = _connect(self.path)
        try:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS router_agents (
                    agent_id TEXT PRIMARY KEY,
                    created_at REAL NOT NULL
                );
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS router_message_log (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id TEXT NOT NULL,
                    message_blob BLOB NOT NULL,
                    producer_id TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    correlation_id TEXT NOT NULL,
                    sequence_number INTEGER NOT NULL,
                    payload_size INTEGER NOT NULL,
                    created_at REAL NOT NULL
                );
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS router_pending_messages (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    agent_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    message_blob BLOB NOT NULL,
                    created_at REAL NOT NULL,
                    FOREIGN KEY(agent_id) REFERENCES router_agents(agent_id) ON DELETE CASCADE
                );
                """
            )
            con.execute("CREATE INDEX IF NOT EXISTS idx_router_pending_agent_seq ON router_pending_messages(agent_id, seq)")
            # Consumer-ACK delivery contract: lease-based in-flight tracking.
            # Migrate databases created before the AckDelivery RPC.
            existing_cols = {
                row[1] for row in con.execute("PRAGMA table_info(router_pending_messages)").fetchall()
            }
            for col, ddl in (
                ("status", "ALTER TABLE router_pending_messages ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'"),
                ("in_flight_since", "ALTER TABLE router_pending_messages ADD COLUMN in_flight_since REAL"),
                ("delivery_attempts", "ALTER TABLE router_pending_messages ADD COLUMN delivery_attempts INTEGER NOT NULL DEFAULT 0"),
            ):
                if ddl is not None and col not in existing_cols:
                    con.execute(ddl)
            con.commit()
        finally:
            con.close()

    def ensure_agent(self, agent_id: str) -> None:
        now = time.time()
        con = _connect(self.path)
        try:
            con.execute(
                "INSERT OR IGNORE INTO router_agents(agent_id, created_at) VALUES (?, ?)",
                (agent_id, now),
            )
            con.commit()
        finally:
            con.close()

    def list_agents(self) -> List[str]:
        con = _connect(self.path)
        try:
            rows = con.execute("SELECT agent_id FROM router_agents ORDER BY created_at ASC, agent_id ASC").fetchall()
            return [row[0] for row in rows]
        finally:
            con.close()

    def load_message_log(self, limit: Optional[int] = None) -> List[dict]:
        """The newest messages (all without a limit), oldest first."""
        con = _connect(self.path)
        try:
            if limit and limit > 0:
                rows = con.execute(
                    "SELECT message_id, producer_id, content_type, correlation_id, sequence_number, payload_size, message_blob, created_at FROM router_message_log ORDER BY seq DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT message_id, producer_id, content_type, correlation_id, sequence_number, payload_size, message_blob, created_at FROM router_message_log ORDER BY seq DESC"
                ).fetchall()

            records: List[dict] = []
            for (
                message_id,
                producer_id,
                content_type,
                correlation_id,
                sequence_number,
                payload_size,
                message_blob,
                created_at,
            ) in reversed(rows):
                records.append(
                    {
                        "message_id": message_id,
                        "producer_id": producer_id,
                        "content_type": content_type,
                        "payload_size": _to_int(payload_size),
                        "correlation_id": correlation_id,
                        "sequence_number": _to_int(sequence_number),
                        "timestamp": _to_float(created_at),
                        "envelope_blob": bytes(message_blob or b""),
                    }
                )
            return records
        finally:
            con.close()

    def accept_message(
        self,
        envelope,
        payload_size: int,
        recipients: Iterable[str],
        max_pending: int,
    ) -> List[str]:
        """Log a message and queue it for each recipient, in one transaction.

        A recipient that already has `max_pending` waiting messages is skipped.
        Returns the recipients the message was queued for.
        """
        now = time.time()
        message_id = str(envelope.message_id or "")
        blob = sqlite3.Binary(envelope.SerializeToString())
        queued: List[str] = []
        with _transaction(self.path) as con:
            con.execute(
                """
                INSERT INTO router_message_log (
                    message_id,
                    message_blob,
                    producer_id,
                    content_type,
                    correlation_id,
                    sequence_number,
                    payload_size,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message_id,
                    blob,
                    str(envelope.producer_id),
                    str(envelope.content_type),
                    str(envelope.correlation_id),
                    _to_int(envelope.sequence_number, 0),
                    payload_size,
                    now,
                ),
            )
            for agent_id in recipients:
                (waiting,) = con.execute(
                    "SELECT COUNT(*) FROM router_pending_messages WHERE agent_id = ? AND status = 'pending'",
                    (agent_id,),
                ).fetchone()
                if waiting >= max_pending:
                    continue
                con.execute(
                    "INSERT INTO router_pending_messages (agent_id, message_id, message_blob, created_at) VALUES (?, ?, ?, ?)",
                    (agent_id, message_id, blob, now),
                )
                queued.append(agent_id)
        return queued

    def claim_next(self, agent_id: str, now: Optional[float] = None) -> Optional[Tuple[int, bytes]]:
        """Mark the agent's oldest pending message in-flight and return it."""
        ts = time.time() if now is None else now
        with _transaction(self.path) as con:
            row = con.execute(
                """
                SELECT seq, message_blob FROM router_pending_messages
                WHERE agent_id = ? AND status = 'pending'
                ORDER BY seq ASC LIMIT 1
                """,
                (agent_id,),
            ).fetchone()
            if row is None:
                return None
            con.execute(
                """
                UPDATE router_pending_messages
                SET status = 'in_flight', in_flight_since = ?, delivery_attempts = delivery_attempts + 1
                WHERE seq = ?
                """,
                (ts, row[0]),
            )
            return int(row[0]), bytes(row[1])

    def discard_message(self, seq: int) -> None:
        """Drop a message that can never be delivered."""
        with _transaction(self.path) as con:
            con.execute("DELETE FROM router_pending_messages WHERE seq = ?", (seq,))

    def ack_delivery(self, seq: int, agent_id: str) -> bool:
        """Consumer acknowledged delivery: release the row.

        Returns True when a row was released; False when the seq is unknown
        (already acked, or back to pending for redelivery).
        """
        with _transaction(self.path) as con:
            return con.execute(
                "DELETE FROM router_pending_messages "
                "WHERE seq = ? AND agent_id = ? AND status = 'in_flight'",
                (seq, agent_id),
            ).rowcount > 0

    def expire_in_flight(self, lease_seconds: float, now: Optional[float] = None) -> int:
        """Make in-flight messages whose lease ran out pending again."""
        ts = time.time() if now is None else now
        return self._return_to_pending("in_flight_since < ?", (ts - float(lease_seconds),))

    def reset_in_flight(self, agent_id: str) -> int:
        """Make one agent's in-flight messages pending again (new stream)."""
        return self._return_to_pending("agent_id = ?", (agent_id,))

    def recover_in_flight(self) -> int:
        """Make every in-flight message pending again.

        Only for a starting router: the streams that held these messages ended
        with the previous process.
        """
        return self._return_to_pending("1", ())

    def _return_to_pending(self, condition: str, args: Tuple) -> int:
        with _transaction(self.path) as con:
            return con.execute(
                "UPDATE router_pending_messages SET status = 'pending', in_flight_since = NULL "
                f"WHERE status = 'in_flight' AND {condition}",
                args,
            ).rowcount

    def pending_counts(self) -> Dict[str, int]:
        """How many messages wait for each agent that has any."""
        con = _connect(self.path)
        try:
            return dict(
                con.execute(
                    "SELECT agent_id, COUNT(*) FROM router_pending_messages "
                    "WHERE status = 'pending' GROUP BY agent_id"
                ).fetchall()
            )
        finally:
            con.close()


class SchedulerStateStore:
    """Persistence helper for scheduler tasks and activity entries."""

    def __init__(self, db_path: str):
        self.path = Path(db_path)
        con = _connect(self.path)
        try:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS scheduler_tasks (
                    task_id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    priority INTEGER NOT NULL,
                    content_type TEXT NOT NULL,
                    params BLOB NOT NULL,
                    scope TEXT NOT NULL,
                    status TEXT NOT NULL,
                    submitted_at REAL NOT NULL,
                    preempt_reason TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS scheduler_activity (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    agent_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    repo_id TEXT NOT NULL,
                    worktree_id TEXT NOT NULL,
                    branch TEXT NOT NULL,
                    description TEXT NOT NULL,
                    timestamp TEXT NOT NULL
                );
                """
            )
            con.execute("CREATE INDEX IF NOT EXISTS idx_scheduler_task_agent ON scheduler_activity(agent_id, task_id)")
            con.commit()
        finally:
            con.close()

    def load_state(self) -> Tuple[Dict[str, dict], Dict[str, List[dict]]]:
        con = _connect(self.path)
        try:
            task_rows = con.execute(
                "SELECT task_id, agent_id, priority, content_type, params, scope, status, submitted_at, preempt_reason FROM scheduler_tasks"
            ).fetchall()
            tasks: Dict[str, dict] = {}
            for row in task_rows:
                params = row[4] if row[4] is not None else b""
                tasks[str(row[0])] = {
                    "agent_id": row[1],
                    "task_id": str(row[0]),
                    "priority": _to_int(row[2]),
                    "content_type": row[3] or "",
                    "params": params,
                    "scope": row[5] or "",
                    "status": row[6] or "pending",
                    "submitted_at": _to_float(row[7]),
                    "preempt_reason": row[8] or "",
                }

            activity_rows = con.execute(
                "SELECT agent_id, task_id, repo_id, worktree_id, branch, description, timestamp FROM scheduler_activity ORDER BY seq ASC"
            ).fetchall()
            activity: Dict[str, List[dict]] = {}
            for agent_id, task_id, repo_id, worktree_id, branch, description, timestamp in activity_rows:
                activity.setdefault(agent_id, []).append(
                    {
                        "task_id": task_id,
                        "repo_id": repo_id or "",
                        "worktree_id": worktree_id or "",
                        "branch": branch or "",
                        "description": description or "",
                        "timestamp": timestamp or "",
                    }
                )

            return tasks, activity
        finally:
            con.close()

    def submit_task(self, task_id: str, task: dict, activity: dict) -> None:
        """Save a task and its first activity entry, in one transaction."""
        now = time.time()
        with _transaction(self.path) as con:
            con.execute(
                """
                INSERT INTO scheduler_tasks (
                    task_id,
                    agent_id,
                    priority,
                    content_type,
                    params,
                    scope,
                    status,
                    submitted_at,
                    preempt_reason,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    agent_id = excluded.agent_id,
                    priority = excluded.priority,
                    content_type = excluded.content_type,
                    params = excluded.params,
                    scope = excluded.scope,
                    status = excluded.status,
                    preempt_reason = excluded.preempt_reason,
                    updated_at = excluded.updated_at
                """,
                (
                    task_id,
                    task.get("agent_id", ""),
                    _to_int(task.get("priority", 0)),
                    task.get("content_type", ""),
                    sqlite3.Binary(task.get("params", b"")),
                    task.get("scope", ""),
                    task.get("status", "pending"),
                    _to_float(task.get("submitted_at", now)),
                    task.get("preempt_reason", ""),
                    now,
                ),
            )
            con.execute(
                """
                INSERT INTO scheduler_activity (
                    agent_id,
                    task_id,
                    repo_id,
                    worktree_id,
                    branch,
                    description,
                    timestamp
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task.get("agent_id", ""),
                    task_id,
                    activity.get("repo_id", ""),
                    activity.get("worktree_id", ""),
                    activity.get("branch", ""),
                    activity.get("description", ""),
                    activity.get("timestamp", ""),
                ),
            )

    def update_task_status(self, task_id: str, status: str, preempt_reason: Optional[str] = None) -> None:
        now = time.time()
        con = _connect(self.path)
        try:
            updates = "status = ?, updated_at = ?"
            args = [status, now, task_id]
            if preempt_reason is not None:
                updates = "status = ?, preempt_reason = ?, updated_at = ?"
                args = [status, preempt_reason, now, task_id]
            con.execute(f"UPDATE scheduler_tasks SET {updates} WHERE task_id = ?", args)
            con.commit()
        finally:
            con.close()

    def clear_activity(self, agent_id: str, task_ids: Optional[Sequence[str]]) -> int:
        """Delete an agent's entries, all of them when no task is named."""
        condition, args = "agent_id = ?", [agent_id]
        if task_ids:
            condition += f" AND task_id IN ({','.join('?' for _ in task_ids)})"
            args += task_ids
        with _transaction(self.path) as con:
            return con.execute(
                f"DELETE FROM scheduler_activity WHERE {condition}", args
            ).rowcount
