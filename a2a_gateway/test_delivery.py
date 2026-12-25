"""HTTP requests through the gateway to the real reference router and scheduler."""
from __future__ import annotations

import json
import os
import socket
import sys
import time
import urllib.request
from concurrent import futures
from pathlib import Path
from unittest import mock

import grpc
import pytest

from sw4rm.acks import build_ack_envelope
from sw4rm.clients.router import RouterClient
from sw4rm.envelope import build_envelope
from sw4rm.protos import common_pb2, scheduler_pb2_grpc

from a2a_gateway import server
from a2a_gateway.server import serve

HIVE = Path(__file__).resolve().parents[1] / "sdks/py_sdk/reference-services/hive"
sys.path.insert(0, str(HIVE))
import router_service  # noqa: E402
import scheduler_service  # noqa: E402


class Stack:
    def __init__(self, tmp_path: Path) -> None:
        self.router = router_service.RouterServiceImpl(db_path=str(tmp_path / "router.sqlite3"))
        self.scheduler = scheduler_service.SchedulerServiceImpl(
            db_path=str(tmp_path / "scheduler.sqlite3"))
        self.router_server = router_service.build_server(self.router)
        self.scheduler_server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
        scheduler_pb2_grpc.add_SchedulerServiceServicer_to_server(
            self.scheduler, self.scheduler_server)
        self.router_addr = self._start(self.router_server)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            http_port = probe.getsockname()[1]
        with mock.patch.dict("os.environ"):
            os.environ.pop("A2A_API_KEY", None)
            os.environ.pop("A2A_AUTH_TOKENS", None)
            _, self.gateway = serve(
                http_port=http_port, router_addr=self.router_addr,
                scheduler_addr=self._start(self.scheduler_server),
            )
        self.url = f"http://127.0.0.1:{http_port}/"
        self.channels: list[grpc.Channel] = []

    @staticmethod
    def _start(server: grpc.Server) -> str:
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        return f"127.0.0.1:{port}"

    def subscribe(self, agent_id: str):
        channel = grpc.insecure_channel(self.router_addr)
        self.channels.append(channel)
        client = RouterClient(channel)
        stream = client.stream_incoming(agent_id)
        deadline = time.monotonic() + 30
        while agent_id not in self.router.get_status()["active_agents"]:
            assert time.monotonic() < deadline, f"{agent_id} did not subscribe"
            time.sleep(0.01)
        return client, stream

    def rpc(self, method: str, params: dict, url: str | None = None) -> dict:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        with urllib.request.urlopen(url or self.url, body, timeout=30) as response:
            return json.load(response)["result"]

    def call(self, method: str, params: dict, url: str | None = None) -> dict:
        return self.rpc(method, params, url)["task"]

    def send(self, target: str, url: str | None = None) -> dict:
        return self.call("SendMessage", {"message": {
            "role": "user", "message_id": "m-1", "parts": [{"text": {"text": "Hello"}}],
            "metadata": {"sw4rm.target_agent": target},
        }}, url)

    def close(self) -> None:
        self.gateway.shutdown()
        self.gateway.server_close()
        for channel in self.channels:
            channel.close()
        self.router_server.stop(0).wait()
        self.scheduler_server.stop(0).wait()
        self.router._sweeper_stop.set()


@pytest.fixture
def stack(tmp_path):
    running = Stack(tmp_path)
    yield running
    running.close()


def _receive(stream):
    """The next delivery; the gateway call has returned, so it is already queued."""
    with futures.ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(next, stream)
        try:
            return result.result(timeout=30)
        except futures.TimeoutError:
            stream.cancel()  # Ends the waiting thread.
            raise AssertionError("no message was delivered") from None


def test_a_subscribed_agent_receives_the_message_and_knows_it_is_the_target(stack):
    worker, inbox = stack.subscribe("worker")
    _, bystander_inbox = stack.subscribe("bystander")

    task = stack.send("worker")
    assert task["status"]["state"] == "submitted", task["status"]

    item = _receive(inbox)
    payload = json.loads(item.msg.payload)
    assert payload["to"] == "worker"
    assert payload["parts"] == [{"text": {"text": "Hello"}}]
    assert payload["a2a_task_id"] == item.msg.correlation_id == task["id"]
    assert item.msg.producer_id == "a2a-gateway"
    assert item.msg.message_type == common_pb2.DATA
    assert worker.ack_delivery("worker", item.seq, item.msg.message_id).recorded

    # The router broadcasts, so another agent sees that the message is not for it.
    assert json.loads(_receive(bystander_inbox).msg.payload)["to"] == "worker"


def test_a_client_can_send_to_the_url_in_the_card(stack):
    _, inbox = stack.subscribe("worker")
    with urllib.request.urlopen(f"{stack.url}.well-known/agent.json", timeout=30) as response:
        cards = [json.load(response), stack.rpc("GetAgentCard", {"agent_id": "worker"})]

    for card in cards:
        task = stack.send("worker", url=card["url"])
        assert task["status"]["state"] == "submitted"
        assert _receive(inbox).msg.correlation_id == task["id"]


def test_a_message_without_any_recipient_is_a_failed_task(stack):
    task = stack.send("worker")
    assert task["status"]["state"] == "failed"
    assert "No recipients" in json.dumps(task["status"]["message"])
    assert stack.scheduler.tasks == {}


def test_cancel_is_recorded_by_the_scheduler_but_not_reported_as_done(stack):
    stack.subscribe("worker")
    task = stack.send("worker")
    record = stack.scheduler.tasks[task["id"]]
    assert (record["agent_id"], record["status"]) == ("worker", "pending")

    status = stack.call("CancelTask", {"task_id": task["id"]})["status"]
    assert record["status"] == "preempted"
    assert status["state"] == "submitted"
    assert "has not confirmed" in json.dumps(status["message"])


def test_the_ack_of_the_real_agent_completes_the_task(stack):
    worker, inbox = stack.subscribe("worker")
    task = stack.send("worker")
    item = _receive(inbox)
    worker.ack_delivery("worker", item.seq, item.msg.message_id)
    worker.send_message(build_envelope(
        producer_id="worker", message_type=common_pb2.DATA, content_type="text/plain",
        payload=b"42", correlation_id=item.msg.correlation_id))
    for stage in (common_pb2.RECEIVED, common_pb2.READ, common_pb2.FULFILLED):
        assert worker.send_message(build_ack_envelope(
            producer_id="worker", ack_for_message_id=item.msg.message_id, ack_stage=stage,
        )).accepted
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        now = stack.call("GetTask", {"task_id": task["id"]})
        if now["status"]["state"] == "completed" and now["artifacts"]:
            break
        time.sleep(0.05)
    assert now["status"]["state"] == "completed"
    assert now["artifacts"][0]["parts"] == [{"text": {"text": "42"}}]


def test_a_dead_router_connection_is_noticed(monkeypatch):
    """Otherwise the gateway and the scheduler would wait on it for ever."""
    connect, seen = grpc.insecure_channel, []
    monkeypatch.setattr(
        grpc, "insecure_channel",
        lambda target, options=(): seen.append(dict(options)) or connect(target, options=options))
    server._connect("127.0.0.1:9").close()
    scheduler_service._router_channel().close()
    assert [options.get("grpc.keepalive_time_ms") for options in seen] == [310_000, 310_000]
