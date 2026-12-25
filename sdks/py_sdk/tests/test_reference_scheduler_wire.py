"""What agents see from the reference scheduler over real gRPC."""
from __future__ import annotations

import sys
import time
from concurrent import futures
from datetime import datetime, timezone
from pathlib import Path

import grpc
import pytest

HIVE_DIR = Path(__file__).resolve().parents[1] / "reference-services" / "hive"
if str(HIVE_DIR) not in sys.path:
    sys.path.insert(0, str(HIVE_DIR))

import scheduler_service as svc  # noqa: E402
from sw4rm.protos import scheduler_pb2, scheduler_pb2_grpc  # noqa: E402

TIMEOUT = 30


@pytest.fixture
def start(tmp_path):
    """Start a scheduler, and with a second call restart it on the same state."""
    running = []

    def start():
        while running:
            running.pop().stop(None).wait()
        server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
        scheduler_pb2_grpc.add_SchedulerServiceServicer_to_server(
            svc.SchedulerServiceImpl(db_path=str(tmp_path / "scheduler.sqlite3")), server
        )
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        running.append(server)
        return scheduler_pb2_grpc.SchedulerServiceStub(grpc.insecure_channel(f"127.0.0.1:{port}"))

    yield start
    for server in running:
        server.stop(None).wait()


def submit(stub, task_id, priority=0, **fields):
    request = scheduler_pb2.SubmitTaskRequest(
        agent_id="worker", task_id=task_id, priority=priority, **fields
    )
    return stub.SubmitTask(request, timeout=TIMEOUT)


def entries(stub):
    request = scheduler_pb2.PollActivityBufferRequest(agent_id="worker")
    return stub.PollActivityBuffer(request, timeout=TIMEOUT).entries


def test_priorities_outside_the_range_are_refused(start):
    stub = start()
    for priority in (-19, 0, 20):
        assert submit(stub, f"ok{priority}", priority).accepted
    for priority in (-20, 21, 500):
        answer = submit(stub, f"bad{priority}", priority)
        assert not answer.accepted
        assert f"priority {priority} is not between -19 (most urgent) and 20" in answer.reason
    assert [entry.task_id for entry in entries(stub)] == ["ok-19", "ok0", "ok20"]


def test_a_task_id_is_used_once_until_its_entry_is_purged(start):
    assert submit(start(), "t1", params=b"first").accepted
    stub = start()
    again = submit(stub, "t1", params=b"second")
    assert not again.accepted and "t1 was already submitted" in again.reason
    assert len(entries(stub)) == 1
    purge = scheduler_pb2.PurgeActivityRequest(agent_id="worker", task_ids=["t1"])
    assert stub.PurgeActivity(purge, timeout=TIMEOUT).purged == 1
    assert submit(stub, "t1", params=b"third").accepted


def test_tasks_without_an_id_get_different_ones(start):
    stub = start()
    assert submit(stub, "task-1").accepted
    assert submit(stub, "").accepted and submit(stub, "").accepted
    assert len({entry.task_id for entry in entries(stub)}) == 3


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs tzset")
def test_activity_times_are_in_utc(start, monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    try:
        stub = start()
        submit(stub, "t1")
        stamp = datetime.strptime(entries(stub)[0].timestamp, "%Y-%m-%dT%H:%M:%SZ")
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        assert abs((now - stamp).total_seconds()) < 600
    finally:
        monkeypatch.undo()
        time.tzset()
