"""What an A2A client sees must be what the SW4RM agent reported."""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent import futures
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import grpc
import pytest

from sw4rm.acks import build_ack_envelope
from sw4rm.clients.router import RouterClient
from sw4rm.envelope import build_envelope
from sw4rm.protos import common_pb2

from a2a_gateway import adapter as adapter_module
from a2a_gateway import server as server_module
from a2a_gateway.adapter import SqliteTaskStore, TaskStore, ack_to_task_state
from a2a_gateway.inbox import AppAck, RouterInbox, parse_ack
from a2a_gateway.server import serve

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdks/py_sdk/reference-services/hive"))
import router_service  # noqa: E402


def _wait(check, what: str):
    deadline = time.monotonic() + 30
    while True:
        result = check()
        if result:
            return result
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.01)


class Router:
    """The reference router on a real port."""

    def __init__(self, folder: Path, address: str = "127.0.0.1:0") -> None:
        self.service = router_service.RouterServiceImpl(db_path=str(folder / "router.sqlite3"))
        self.server = router_service.build_server(self.service)
        self.address = f"127.0.0.1:{self.server.add_insecure_port(address)}"
        self.server.start()

    def stop(self) -> None:
        self.server.stop(0).wait()
        self.service._sweeper_stop.set()


class Gateway:
    def __init__(self, router_addr: str, env: dict | None = None, **options) -> None:
        clean = {k: v for k, v in os.environ.items() if not k.startswith("A2A_")}
        with mock.patch.dict("os.environ", {**clean, **(env or {})}, clear=True):
            self.adapter, self.http = serve(
                http_port=0, router_addr=router_addr, scheduler_addr="127.0.0.1:1", **options)
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"

    def close(self) -> None:
        self.http.shutdown()
        self.http.server_close()

    def rpc(self, method: str, params: dict, token: str = "") -> dict:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        request = urllib.request.Request(self.url, body, {"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)

    def send(self, target: str = "worker", token: str = "") -> dict:
        message = {"role": "user", "message_id": "m", "parts": [{"text": {"text": "Hello"}}],
                   "metadata": {"sw4rm.target_agent": target}}
        return self.rpc("SendMessage", {"message": message}, token)["result"]["task"]

    def task(self, task_id: str, token: str = "") -> dict:
        return self.rpc("GetTask", {"task_id": task_id}, token)["result"]["task"]

    def wait_state(self, task_id: str, state: str, token: str = "") -> dict:
        def reached():
            task = self.task(task_id, token)
            return task if task["status"]["state"] == state else None
        return _wait(reached, state)

    def health(self) -> int:
        try:
            with urllib.request.urlopen(self.url + "/healthz", timeout=30) as response:
                return response.status
        except urllib.error.HTTPError as error:
            return error.code


class Agent:
    """A SW4RM agent that uses only the SDK client."""

    def __init__(self, router: Router, name: str = "worker") -> None:
        self.name = name
        self.channel = grpc.insecure_channel(router.address)
        self.client = RouterClient(self.channel)
        self.stream = self.client.stream_incoming(name)
        self.stream.initial_metadata()  # The router knows the agent now.

    def receive(self):
        item = next(self.stream)
        self.client.ack_delivery(self.name, item.seq, item.msg.message_id)
        return item.msg

    def ack(self, message_id: str, stage: int, **fields):
        return self.client.send_message(build_ack_envelope(
            producer_id=self.name, ack_for_message_id=message_id, ack_stage=stage, **fields))

    def reply(self, correlation_id: str, payload: bytes, content_type: str = "text/plain"):
        envelope = build_envelope(
            producer_id=self.name, message_type=common_pb2.DATA, content_type=content_type,
            payload=payload, correlation_id=correlation_id)
        self.client.send_message(envelope)
        return envelope


@pytest.fixture
def router(tmp_path):
    running = Router(tmp_path)
    yield running
    running.stop()


@pytest.fixture
def start(router):
    gateways = []

    def start_gateway(**options) -> Gateway:
        gateways.append(Gateway(router.address, **options))
        return gateways[-1]

    yield start_gateway
    for gateway in gateways:
        gateway.close()


def test_the_target_moves_the_task_and_its_reply_is_attached(start, router):
    gateway, agent = start(), Agent(router)
    task = gateway.send()
    assert task["status"]["state"] == "submitted"

    message = agent.receive()
    assert message.correlation_id == message.message_id == task["id"]
    assert agent.ack(message.message_id, common_pb2.RECEIVED).accepted
    gateway.wait_state(task["id"], "working")
    agent.reply(message.correlation_id, b'{"parts": [{"text": {"text": "42"}}]}')
    agent.ack(message.message_id, common_pb2.READ)
    agent.ack(message.message_id, common_pb2.FULFILLED, note="all done")

    done = gateway.wait_state(task["id"], "completed")
    assert done["status"]["message"]["parts"] == [{"text": {"text": "all done"}}]
    assert [a["parts"] for a in done["artifacts"]] == [[{"text": {"text": "42"}}]]
    # The gateway acknowledged every delivery, so nothing stays in its queue.
    _wait(lambda: not router.service._state_store.pending_counts(), "an empty queue")


@pytest.mark.parametrize("stage, code, state, text", [
    (common_pb2.FULFILLED, 0, "completed", None),
    (common_pb2.REJECTED, common_pb2.PERMISSION_DENIED, "rejected", "PERMISSION_DENIED"),
    (common_pb2.FAILED, common_pb2.INTERNAL_ERROR, "failed", "INTERNAL_ERROR"),
    (common_pb2.TIMED_OUT, 0, "failed", "timeout"),
    (common_pb2.FAILED, common_pb2.FORCED_PREEMPTION, "canceled", "FORCED_PREEMPTION"),
])
def test_final_acks(start, router, stage, code, state, text):
    gateway, agent = start(), Agent(router)
    task = gateway.send()
    agent.ack(task["id"], stage, error_code=code)
    status = gateway.wait_state(task["id"], state)["status"]
    assert text in json.dumps(status["message"]) if text else status["message"] is None


def test_every_ack_stage_has_a_state():
    for stage in common_pb2.AckStage.values():
        if stage:
            assert ack_to_task_state(AppAck("m", stage, 0, ""))


def test_a_finished_task_never_changes_again(start, router, caplog):
    gateway, agent = start(), Agent(router)
    task = gateway.send()
    agent.ack(task["id"], common_pb2.REJECTED, note="no")
    before = gateway.wait_state(task["id"], "rejected")
    with caplog.at_level("INFO", "a2a-gateway"):
        agent.ack(task["id"], common_pb2.FULFILLED)
        agent.ack(task["id"], common_pb2.RECEIVED)
        _wait(lambda: caplog.text.count("is already rejected") == 2, "both late ACKs")
    assert gateway.task(task["id"]) == before
    assert gateway.rpc("CancelTask", {"task_id": task["id"]})["result"]["task"] == before


def test_only_the_target_can_change_a_task(start, router, caplog):
    gateway, target, other = start(), Agent(router), Agent(router, "bystander")
    task = gateway.send()
    other.ack(task["id"], common_pb2.FULFILLED)
    other.reply(task["id"], b"forged")
    _wait(lambda: caplog.text.count("not its target") == 2, "both messages")
    assert gateway.task(task["id"]) == task
    target.ack(task["id"], common_pb2.FULFILLED)
    gateway.wait_state(task["id"], "completed")


def test_a_target_that_never_answers_ends_as_failed(start, router):
    gateway = start(ack_timeout=0.3, task_timeout=60)
    Agent(router)
    status = gateway.wait_state(gateway.send("nobody")["id"], "failed")["status"]
    assert "nobody did not acknowledge" in json.dumps(status["message"])


def test_a_target_that_stops_after_receiving_ends_as_failed(start, router):
    gateway, agent = start(ack_timeout=0.5, task_timeout=1.5), Agent(router)
    task = gateway.send()
    agent.ack(task["id"], common_pb2.RECEIVED)
    gateway.wait_state(task["id"], "working")
    time.sleep(0.6)
    assert gateway.task(task["id"])["status"]["state"] == "working"
    status = gateway.wait_state(task["id"], "failed")["status"]
    assert "sent no final ACK" in json.dumps(status["message"])


def test_no_recipient_is_a_failed_task(start):
    status = start().send()["status"]
    assert (status["state"], "NO_ROUTE" in json.dumps(status)) == ("failed", True)


def test_replies_are_deduplicated_bounded_and_always_json(start, router, monkeypatch):
    monkeypatch.setattr(adapter_module, "MAX_ARTIFACT_BYTES", 2000)
    gateway, agent = start(), Agent(router)
    task = gateway.send()
    first = agent.reply(task["id"], b"\x89PNG\xff", "image/png")
    agent.client.send_message(first)
    for text in (b"two", b"x" * 2000):
        agent.reply(task["id"], text)
    agent.ack(task["id"], common_pb2.FULFILLED)
    parts = [a["parts"][0] for a in gateway.wait_state(task["id"], "completed")["artifacts"]]
    assert parts == [{"file": {"bytes": "iVBOR/8=", "mime_type": "image/png"}},
                     {"text": {"text": "two"}}]


def test_each_token_gets_the_answers_for_its_own_producer(start, router):
    gateway = start(env={"A2A_AUTH_TOKENS": '{"t1": "caller-1", "t2": "caller-2"}'})
    agent = Agent(router)
    for token, producer in (("t1", "caller-1"), ("t2", "caller-2")):
        task = gateway.send(token=token)
        message = agent.receive()
        assert message.producer_id == producer
        agent.ack(message.message_id, common_pb2.FULFILLED)
        gateway.wait_state(task["id"], "completed", token)


def test_health_follows_the_router_and_the_stream_recovers(start, router, tmp_path):
    gateway = start()
    _wait(lambda: gateway.health() == 200, "a connection")
    router.stop()
    _wait(lambda: gateway.health() == 503, "the loss of the router")
    status = gateway.send()["status"]
    assert (status["state"], "UNAVAILABLE" in json.dumps(status)) == ("failed", True)

    again = Router(tmp_path, router.address)
    try:
        _wait(lambda: gateway.health() == 200, "a new connection")
        agent = Agent(again)
        task = gateway.send()
        agent.ack(task["id"], common_pb2.FULFILLED)
        gateway.wait_state(task["id"], "completed")
    finally:
        again.stop()


def test_a_task_sent_after_an_outage_waits_for_the_stream(monkeypatch):
    """The router refuses an ACK for a producer that never opened a stream."""
    monkeypatch.setattr("a2a_gateway.inbox.SUBSCRIBE_WAIT_S", 1.0)
    down = threading.Event()
    down.set()
    calls = []

    class Stream:
        def initial_metadata(self):
            calls.append(not down.is_set())

        def done(self):
            return down.is_set()

        def __iter__(self):
            stopped.wait(0 if down.is_set() else 30)
            return iter(())

        def cancel(self):
            stopped.set()

    stopped = threading.Event()
    inbox = RouterInbox(mock.Mock(), ["me"], lambda envelope: None)
    monkeypatch.setattr(inbox, "_client", mock.Mock(stream_incoming=lambda producer: Stream()))
    inbox.start()
    try:
        _wait(lambda: len(calls) == 5, "five failures")  # The next attempt is 1.6 s away.
        down.clear()
        inbox.wait_subscribed("me")
        assert calls[-1]
    finally:
        inbox.stop()


def test_the_first_request_waits_for_the_stream(router, monkeypatch):
    """A request can arrive before the start of the gateway is finished."""
    seen = []

    def start_http_server(adapter, *args, **kwargs):
        monkeypatch.setattr("a2a_gateway.inbox.SUBSCRIBE_WAIT_S", 0.1)
        adapter.inbox.wait_subscribed("a2a-gateway")
        seen.append(adapter.inbox)
        return original(adapter, *args, **kwargs)

    original = server_module.start_http_server
    monkeypatch.setattr(server_module, "start_http_server", start_http_server)
    gateway = Gateway(router.address)
    gateway.close()
    assert seen == [gateway.adapter.inbox]


def test_a_routing_timeout_says_that_the_message_may_be_queued(tmp_path, monkeypatch):
    monkeypatch.setattr(server_module, "RPC_TIMEOUT_S", 0.5)
    monkeypatch.setattr(router_service.RouterServiceImpl, "SendMessage", lambda *_: time.sleep(2))
    router = Router(tmp_path)
    gateway = Gateway(router.address)
    try:
        assert "may still have queued" in json.dumps(gateway.send()["status"])
    finally:
        gateway.close()
        router.stop()


def _silent():
    server = socket.create_server(("127.0.0.1", 0))
    return server.getsockname()[1], server.close


def _http():
    server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1], lambda: (server.shutdown(), server.server_close())


def _other_service():
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    return port, lambda: server.stop(0).wait()


@pytest.mark.parametrize("other", [_silent, _http, _other_service])
def test_a_server_that_is_no_router_gives_a_prompt_failure(monkeypatch, other):
    monkeypatch.setattr(server_module, "RPC_TIMEOUT_S", 1.0)
    monkeypatch.setattr("a2a_gateway.inbox.SUBSCRIBE_WAIT_S", 0.1)
    port, stop = other()
    gateway = Gateway(f"127.0.0.1:{port}")
    try:
        started = time.monotonic()
        status = gateway.send()["status"]
        assert status["state"] == "failed"
        assert "Routing failed" in json.dumps(status)
        assert time.monotonic() - started < 15
        _wait(lambda: gateway.health() == 503, "the health check to fail")
    finally:
        gateway.close()
        stop()


def test_sigterm_ends_the_process_cleanly(router):
    process = subprocess.Popen(
        [sys.executable, "-m", "a2a_gateway.server", "--http-port", "0", "--router", router.address],
        cwd=ROOT, stderr=subprocess.PIPE, text=True)
    try:
        for line in process.stderr:
            if "Gateway ready" in line:
                break
        process.send_signal(signal.SIGTERM)
        rest = process.communicate(timeout=60)[1]
    finally:
        process.kill()
    assert process.returncode == 0, rest
    assert "Traceback" not in rest


def test_a_signal_at_the_start_of_the_wait_ends_the_process():
    script = """
import os, signal, sys, threading
from types import SimpleNamespace
from a2a_gateway import server
nothing = SimpleNamespace(shutdown=lambda: None, server_close=lambda: None)
server.serve = lambda **settings: (None, nothing)
def trace(frame, event, value):
    if frame.f_code is threading.Condition.wait.__code__:  # It holds a lock here.
        sys.settrace(None)
        signal.raise_signal(signal.SIGTERM)
    return trace
threading.Timer(1, os.kill, (os.getpid(), signal.SIGTERM)).start()
sys.argv[1:] = []
sys.settrace(trace)
server.main()
"""
    subprocess.run([sys.executable, "-c", script], cwd=ROOT, check=True, timeout=20)


def test_a_full_store_answers_try_again_and_expired_tasks_make_room(start, router):
    gateway = start(task_store=TaskStore(max_tasks=1), ack_timeout=0.5)
    Agent(router)
    first = gateway.send()
    with pytest.raises(urllib.error.HTTPError) as error:
        gateway.send()
    assert (error.value.code, "Try again" in error.value.read().decode()) == (503, True)
    time.sleep(0.6)
    assert gateway.send()["status"]["state"] == "submitted"
    assert "not found" in gateway.rpc("GetTask", {"task_id": first["id"]})["result"]["error"]


def test_a_stored_task_is_finished_by_the_next_gateway(start, router, tmp_path):
    path = str(tmp_path / "tasks.db")
    agent = Agent(router)
    old = Gateway(router.address, task_store=SqliteTaskStore(path))
    task = old.send()
    old.close()
    new = start(task_store=SqliteTaskStore(path))
    agent.ack(task["id"], common_pb2.FULFILLED)
    new.wait_state(task["id"], "completed")


@pytest.mark.parametrize("content_type, payload, expected", [
    ("application/json", b'{"ack_for_message_id":"m","ack_stage":3,"note":"n"}',
     AppAck("m", common_pb2.FULFILLED, 0, "n")),
    ("application/json", b'{"ack_for_message_id":"m","ack_stage":"FAILED","error_code":"NO_ROUTE"}',
     AppAck("m", common_pb2.FAILED, common_pb2.NO_ROUTE, "")),
    ("application/protobuf", common_pb2.Ack(
        ack_for_message_id="m", ack_stage=common_pb2.READ).SerializeToString(),
     AppAck("m", common_pb2.READ, 0, "")),
    ("application/json", b'{"ack_for_message_id":"m","ack_stage":99}', None),
    ("application/json", b'{"ack_for_message_id":"m","ack_stage":0}', None),
    ("application/json", b'{"ack_for_message_id":"","ack_stage":3}', None),
    ("application/json", b'{"ack_for_message_id":["m"],"ack_stage":[3]}', None),
    ("application/json", b"[3]", None),
    ("application/json", b"\xff", None),
    ("application/protobuf", b"\xff", None),
])
def test_ack_payloads(content_type, payload, expected):
    assert parse_ack(common_pb2.Envelope(content_type=content_type, payload=payload)) == expected
