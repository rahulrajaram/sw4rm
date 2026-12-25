"""Every client call ends in time, and fails with the documented errors."""
from __future__ import annotations

import inspect
import threading
import time
from concurrent import futures

import grpc
import pytest

import sw4rm.clients as clients
from sw4rm import constants as C
from sw4rm.clients.protocol_methods import PROTOCOL_METHODS
from sw4rm.error_mapping import DEFAULT_MAPPER
from sw4rm.exceptions import RPCError, TimeoutError as OperationTimeoutError
from sw4rm.protos import router_pb2, tool_pb2


class Server(grpc.GenericRpcHandler):
    """Answers each RPC with ``answer(path, request, context)``."""

    def __init__(self):
        self.answer = None
        self.calls = []
        self.stop = threading.Event()
        self._server = grpc.server(futures.ThreadPoolExecutor(max_workers=20))
        self._server.add_generic_rpc_handlers((self,))
        port = self._server.add_insecure_port("127.0.0.1:0")
        self._server.start()
        self.channel = grpc.insecure_channel(f"127.0.0.1:{port}")

    def service(self, details):
        path = details.method
        streaming = PROTOCOL_METHODS[path][2]

        def handle(request, context):
            self.calls.append((path, context.time_remaining()))
            return self.answer(path, request, context)

        make = grpc.unary_stream_rpc_method_handler if streaming else grpc.unary_unary_rpc_method_handler
        return make(handle)

    def close(self):
        self.stop.set()
        self.channel.close()
        self._server.stop(None).wait()


@pytest.fixture
def server():
    server = Server()
    yield server
    server.close()


GRPC_CLIENTS = [
    clients.RouterClient, clients.RegistryClient, clients.SchedulerClient, clients.HitlClient,
    clients.LoggingClient, clients.ToolClient, clients.ActivityClient, clients.WorktreeClient,
    clients.ReasoningClient, clients.ConnectorClient, clients.NegotiationClient,
    clients.SchedulerPolicyClient,
]
STREAMS = {"stream_incoming", "call_stream"}


def unary_calls():
    for client in GRPC_CLIENTS:
        for name, method in inspect.getmembers(client, inspect.isfunction):
            if not name.startswith("_") and name not in STREAMS:
                yield pytest.param(client, name, id=f"{client.__name__}.{name}")


def arguments(method):
    """Give every required parameter a value of the type it is annotated with."""
    values = {"int": 1, "float": 1.0, "bytes": b"x", "dict": {}, "Any": {}, "bool": True}
    required = [
        p for p in inspect.signature(method).parameters.values() if p.default is p.empty
    ]
    return {
        p.name: [] if p.annotation.startswith("list") else values.get(p.annotation, "x")
        for p in required
    }


@pytest.mark.parametrize("client, name", unary_calls())
def test_a_silent_server_ends_every_unary_call(server, client, name):
    server.answer = lambda path, request, context: server.stop.wait(60)
    method = getattr(client(server.channel, timeout=0.3), name)
    started = time.monotonic()
    with pytest.raises(OperationTimeoutError) as caught:
        method(**arguments(method))
    assert time.monotonic() - started < 20
    assert caught.value.status_code == "DEADLINE_EXCEEDED"


@pytest.mark.parametrize("client", GRPC_CLIENTS)
def test_the_default_deadline_is_30_seconds_except_for_a_person(server, client):
    server.answer = lambda path, request, context: context.abort(grpc.StatusCode.ABORTED, "")
    name = next(p.values[1] for p in unary_calls() if p.values[0] is client)
    method = getattr(client(server.channel), name)
    with pytest.raises(RPCError):
        method(**arguments(method))
    remaining = server.calls[0][1]
    if client is clients.HitlClient:  # A person may take longer than any default.
        assert remaining is None or remaining > 24 * 3600
    else:
        assert 5 < remaining < 31  # clocks differ a little


def test_streams_have_no_deadline(server):
    def answer(path, request, context):
        yield tool_pb2.ToolFrame(final=True).SerializeToString() if "tool" in path else b""

    server.answer = answer
    list(clients.RouterClient(server.channel).stream_incoming("a"))
    list(clients.ToolClient(server.channel).call_stream({}))
    list(clients.ProtocolClient(server.channel).stream(
        "/sw4rm.router.RouterService/StreamIncoming", router_pb2.StreamRequest(agent_id="a")))
    assert len(server.calls) == 3
    assert all(left is None or left > 10**6 for _, left in server.calls)


@pytest.mark.parametrize("status, code", [
    ("UNAVAILABLE", C.NO_ROUTE), ("PERMISSION_DENIED", C.PERMISSION_DENIED),
    ("INVALID_ARGUMENT", C.VALIDATION_ERROR), ("INTERNAL", C.INTERNAL_ERROR),
])
def test_a_failed_call_is_an_rpc_error_of_both_kinds(server, status, code):
    server.answer = lambda path, request, context: context.abort(grpc.StatusCode[status], "why")
    for kind in (RPCError, grpc.RpcError):
        with pytest.raises(kind) as caught:
            clients.RouterClient(server.channel).send_message({"message_id": "m"})
        error = caught.value
        assert (error.status_code, error.details, error.error_code) == (status, "why", code)
        assert (error.code().name, error.details()) == (status, "why")
        assert error.trailing_metadata() is not None
        assert DEFAULT_MAPPER.map_exception(error) == code
        assert "why" in str(error) and error.to_dict()["details"] == "why"


def test_a_message_above_the_limit_is_named_as_such(server):
    server.answer = lambda path, request, context: b""
    with pytest.raises(RPCError) as caught:
        clients.RouterClient(server.channel).send_message({"payload": b"x" * (4 * 1024 * 1024 + 1)})
    assert caught.value.error_code == C.OVERSIZE_PAYLOAD


@pytest.mark.parametrize("policy", [
    {"timeout": {"nanos": 300_000_000}},
    {"budget_wall_ms": 300},
    {"timeout": {"seconds": 60}, "budget_wall_ms": 300},
])
def test_the_policy_limits_a_tool_call_and_it_is_sent_once(server, policy):
    server.answer = lambda path, request, context: server.stop.wait(60)
    tool = clients.ToolClient(server.channel)
    with pytest.raises(OperationTimeoutError) as caught:
        tool.call({"call_id": "c", "policy": {**policy, "max_retries": 3}})
    assert caught.value.timeout_ms == 300
    assert caught.value.to_dict()["type"] == "TimeoutError"
    assert len(server.calls) == 1


def test_a_policy_can_allow_more_than_the_default(server):
    server.answer = lambda path, request, context: b""
    clients.ToolClient(server.channel).call({"policy": {"timeout": {"seconds": 600}}})
    assert server.calls[0][1] > 500


def frames(*finals):
    def answer(path, request, context):
        for number, final in enumerate(finals):
            yield tool_pb2.ToolFrame(frame_no=number, final=final).SerializeToString()

    return answer


def test_a_tool_stream_without_a_final_frame_is_incomplete(server):
    server.answer = frames(False, False)
    received = []
    with pytest.raises(RPCError, match="incomplete"):
        for frame in clients.ToolClient(server.channel).call_stream({"call_id": "c"}):
            received.append(frame.frame_no)
    assert received == [0, 1]


def test_a_complete_tool_stream_ends(server):
    server.answer = frames(False, True)
    stream = clients.ToolClient(server.channel).call_stream({"call_id": "c"})
    assert [frame.final for frame in stream] == [False, True]
    assert stream.code() is grpc.StatusCode.OK
    assert list(stream.initial_metadata()) == []


def test_a_stream_can_be_cancelled(server):
    def answer(path, request, context):
        server.stop.wait(60)
        yield b""

    server.answer = answer
    stream = clients.RouterClient(server.channel).stream_incoming("a")
    assert not stream.done()  # The A2A gateway uses this and initial_metadata().
    stream.cancel()
    assert stream.done()
    with pytest.raises(RPCError) as caught:
        next(stream)
    assert caught.value.status_code == "CANCELLED"


def test_missing_generated_code_names_a_remedy_for_package_users(monkeypatch, caplog):
    monkeypatch.setitem(__import__("sys").modules, "sw4rm.protos", None)
    client = clients.RouterClient(None)
    assert "sw4rm.protos" in caplog.text
    with pytest.raises(RuntimeError, match="Protobuf stubs not generated. Reinstall sw4rm-sdk"):
        client.stream_incoming("a")
