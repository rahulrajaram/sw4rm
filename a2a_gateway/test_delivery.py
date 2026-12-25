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

from sw4rm.clients.router import RouterClient
from sw4rm.protos import common_pb2, scheduler_pb2_grpc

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
    assert task["status"]["state"] == "working", task["status"]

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
        assert task["status"]["state"] == "working"
        assert _receive(inbox).msg.correlation_id == task["id"]


def test_a_message_without_any_recipient_is_a_failed_task(stack):
    task = stack.send("worker")
    assert task["status"]["state"] == "failed"
    assert "No recipients" in json.dumps(task["status"]["message"])
    assert stack.scheduler.tasks == {}


def test_get_and_cancel_follow_the_task_in_the_scheduler(stack):
    stack.subscribe("worker")
    task = stack.send("worker")
    record = stack.scheduler.tasks[task["id"]]
    assert (record["agent_id"], record["status"]) == ("worker", "pending")

    params = {"task_id": task["id"]}
    assert stack.call("GetTask", params)["status"]["state"] == "working"
    assert stack.call("CancelTask", params)["status"]["state"] == "canceled"
    assert record["status"] == "preempted"
    assert stack.call("GetTask", params)["status"]["state"] == "canceled"
