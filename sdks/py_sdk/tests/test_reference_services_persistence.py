from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

HIVE_DIR = Path(__file__).resolve().parents[1] / "reference-services" / "hive"
if str(HIVE_DIR) not in sys.path:
    sys.path.insert(0, str(HIVE_DIR))

from sw4rm.protos import common_pb2, registry_pb2, router_pb2, scheduler_pb2
from registry_service import RegistryServiceImpl
from router_service import RouterServiceImpl
from scheduler_service import SchedulerServiceImpl


def _state_db(tmp_path: Path, name: str) -> str:
    return str(tmp_path / name)


class _ActiveContext:
    def is_active(self) -> bool:
        return True

    def add_callback(self, callback) -> bool:
        return True

    def send_initial_metadata(self, metadata) -> None:
        pass


def _disk_full(*args, **kwargs):
    raise sqlite3.OperationalError("disk full")


def test_failed_registry_write_changes_nothing_in_memory(tmp_path: Path, monkeypatch) -> None:
    registry = RegistryServiceImpl(db_path=_state_db(tmp_path, "registry.sqlite3"))

    def register(agent_id):
        registry.RegisterAgent(
            registry_pb2.RegisterAgentRequest(
                agent=registry_pb2.AgentDescriptor(agent_id=agent_id)
            ),
            None,
        )

    register("agent-1")
    before = registry.get_registered_agents()["agent-1"].copy()
    monkeypatch.setattr(registry.state, "save_agent", _disk_full)
    monkeypatch.setattr(registry.state, "delete_agent", _disk_full)

    with pytest.raises(sqlite3.OperationalError):
        register("agent-2")
    with pytest.raises(sqlite3.OperationalError):
        registry.Heartbeat(
            registry_pb2.HeartbeatRequest(agent_id="agent-1", state=5, health={"a": "b"}), None
        )
    with pytest.raises(sqlite3.OperationalError):
        registry.DeregisterAgent(registry_pb2.DeregisterAgentRequest(agent_id="agent-1"), None)
    assert registry.get_registered_agents() == {"agent-1": before}


def test_failed_scheduler_write_changes_nothing_in_memory(tmp_path: Path, monkeypatch) -> None:
    scheduler = SchedulerServiceImpl(db_path=_state_db(tmp_path, "scheduler.sqlite3"))
    scheduler.SubmitTask(scheduler_pb2.SubmitTaskRequest(agent_id="a", task_id="t-1"), None)
    monkeypatch.setattr(scheduler.state, "submit_task", _disk_full)
    monkeypatch.setattr(scheduler.state, "update_task_status", _disk_full)

    with pytest.raises(sqlite3.OperationalError):
        scheduler.SubmitTask(scheduler_pb2.SubmitTaskRequest(agent_id="a", task_id="t-2"), None)
    with pytest.raises(sqlite3.OperationalError):
        scheduler.RequestPreemption(scheduler_pb2.PreemptRequest(task_id="t-1"), None)
    assert {task: record["status"] for task, record in scheduler.tasks.items()} == {"t-1": "pending"}
    assert len(scheduler.activity["a"]) == 1


def test_registry_service_persists_agents(tmp_path: Path) -> None:
    db_path = _state_db(tmp_path, "registry.sqlite3")

    first = RegistryServiceImpl(db_path=db_path)
    register = registry_pb2.RegisterAgentRequest(
        agent=registry_pb2.AgentDescriptor(
            agent_id="agent-1",
            name="Agent One",
            description="persistent agent",
        )
    )
    first.RegisterAgent(register, None)
    assert "agent-1" in first.agents

    second = RegistryServiceImpl(db_path=db_path)
    assert "agent-1" in second.agents
    assert second.agents["agent-1"]["name"] == "Agent One"

    second.Heartbeat(
        registry_pb2.HeartbeatRequest(agent_id="agent-1", health={"mode": "ready"}, state=0),
        None,
    )
    third = RegistryServiceImpl(db_path=db_path)
    assert third.agents["agent-1"].get("health", {}).get("mode") == "ready"


def test_router_service_persists_pending_messages(tmp_path: Path) -> None:
    db_path = _state_db(tmp_path, "router.sqlite3")

    first = RouterServiceImpl(db_path=db_path)
    first._ensure_agent_queue("worker-a")
    first._ensure_agent_queue("worker-b")

    payload = common_pb2.Envelope(
        message_id="msg-1",
        producer_id="scheduler",
        message_type=common_pb2.MessageType.DATA,
        content_type="application/json",
        payload=b'{"ok":true}',
        correlation_id="corr-1",
        sequence_number=1,
        idempotency_token="id-1",
    )
    first.SendMessage(router_pb2.SendMessageRequest(msg=payload), None)

    second = RouterServiceImpl(db_path=db_path)
    assert second.get_status()["queue_sizes"] == {"worker-a": 1, "worker-b": 1}
    stream = second.StreamIncoming(router_pb2.StreamRequest(agent_id="worker-a"), _ActiveContext())
    assert next(stream).msg.message_id == "msg-1"
    stream.close()


def test_scheduler_service_persists_tasks_and_activity(tmp_path: Path) -> None:
    db_path = _state_db(tmp_path, "scheduler.sqlite3")

    submitter = SchedulerServiceImpl(db_path=db_path)
    submit_res = submitter.SubmitTask(
        scheduler_pb2.SubmitTaskRequest(
            agent_id="agent-1",
            task_id="task-1",
            priority=5,
            scope="analysis",
            params=b'{"goal":"run"}',
            content_type="application/json",
        ),
        None,
    )
    assert submit_res.accepted is True
    assert "task-1" in submitter.tasks

    pollter = SchedulerServiceImpl(db_path=db_path)
    poll = pollter.PollActivityBuffer(scheduler_pb2.PollActivityBufferRequest(agent_id="agent-1"), None)
    assert len(poll.entries) == 1
    assert poll.entries[0].task_id == "task-1"

    request = scheduler_pb2.PreemptRequest(agent_id="agent-1", task_id="task-1", reason="manual stop")
    preempt = pollter.RequestPreemption(request, None)
    assert preempt.enqueued is True

    purger = SchedulerServiceImpl(db_path=db_path)
    assert purger.tasks["task-1"]["status"] == "preempted"
    purged = purger.PurgeActivity(scheduler_pb2.PurgeActivityRequest(agent_id="agent-1", task_ids=["task-1"]), None)
    assert purged.purged == 1
