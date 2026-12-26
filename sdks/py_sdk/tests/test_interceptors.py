import asyncio
import os
import runpy
import socket
import subprocess
import sys
import threading
from concurrent import futures
from pathlib import Path

import grpc  # type: ignore
import pytest
from unittest.mock import patch
from sw4rm import tracing
from sw4rm.clients import RouterClient
from sw4rm.config import AgentConfig
from sw4rm.exceptions import RPCError
from sw4rm.interceptors import (
    CorrelationIdClientInterceptor,
    TracingClientInterceptor,
    channel_with_interceptors,
)


class DummyDetails(grpc.ClientCallDetails):  # type: ignore
    def __init__(self):
        self.method = '/x'
        self.timeout = 1
        self.metadata = (('foo','bar'),)
        self.credentials = None
        self.wait_for_ready = None
        self.compression = None


def test_correlation_id_interceptor_adds_metadata():
    ic = CorrelationIdClientInterceptor(correlation_id='cid-1', user_agent='ua')
    # simulate unary-unary path
    def cont(details, req):
        # Ensure metadata contains our headers
        md = dict(details.metadata)
        assert md.get('x-correlation-id') == 'cid-1'
        assert md.get('user-agent') == 'ua'
        return 'ok'
    assert ic.intercept_unary_unary(cont, DummyDetails(), b'') == 'ok'


def test_channel_with_interceptors_base_channel():
    ch = channel_with_interceptors('localhost:9')
    assert ch is not None


def test_tracing_client_interceptor_adds_trace_metadata():
    current_trace = tracing.TraceContext(trace_id="trace-id", span_id="span-id")
    details = DummyDetails()

    with patch("sw4rm.interceptors.tracing.get_current_trace", return_value=current_trace), patch(
        "sw4rm.interceptors.tracing.trace_context_to_metadata",
        return_value={"x-sw4rm-trace-id": "trace-id", "x-sw4rm-span-id": "span-id"},
    ):
        ic = TracingClientInterceptor()

        def cont(details_arg, _request):
            md = dict(details_arg.metadata)
            assert md["foo"] == "bar"
            assert md["x-sw4rm-trace-id"] == "trace-id"
            assert md["x-sw4rm-span-id"] == "span-id"
            return "ok"

        assert ic.intercept_unary_unary(cont, details, b"payload") == "ok"


def test_tracing_client_interceptor_without_current_trace():
    details = DummyDetails()
    with patch("sw4rm.interceptors.tracing.get_current_trace", return_value=None):
        ic = TracingClientInterceptor()

        def cont(details_arg, _request):
            return dict(details_arg.metadata)

        assert ic.intercept_unary_unary(cont, details, b"payload") == {
            "foo": "bar",
        }


class _Echo(grpc.GenericRpcHandler):
    """Answers every kind of call with the request metadata it received."""

    def service(self, details):
        kind = details.method.rsplit("/", 1)[1]
        seen = repr(sorted((key, value) for key, value in details.invocation_metadata)).encode()

        def one(_request, _context):
            return seen

        def many(_request, _context):
            yield seen

        return getattr(grpc, f"{kind}_rpc_method_handler")(many if kind.endswith("stream") else one)


@pytest.fixture
def server_port():
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
    server.add_generic_rpc_handlers((_Echo(),))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    yield port
    server.stop(None)


@pytest.mark.parametrize("prefix", ["", "http://"])
@pytest.mark.parametrize("kind", ["unary_unary", "unary_stream", "stream_unary", "stream_stream"])
def test_interceptors_work_on_a_real_channel(server_port, kind, prefix):
    trace = tracing.TraceContext(trace_id="a" * 32, span_id="b" * 16)
    with channel_with_interceptors(
        f"{prefix}127.0.0.1:{server_port}",
        CorrelationIdClientInterceptor(correlation_id="cid-1", user_agent="my-agent"),
        TracingClientInterceptor(),
    ) as channel, tracing.with_trace_context(trace):
        call = getattr(channel, kind)(f"/test.Echo/{kind}")
        request = iter([b"x"]) if kind.startswith("stream") else b"x"
        reply = call(request, timeout=10, metadata=(("mine", "kept"),))
        [seen] = list(reply) if kind.endswith("stream") else [reply]
    metadata = eval(seen)  # our own server wrote it with repr
    assert ("x-correlation-id", "cid-1") in metadata
    assert ("mine", "kept") in metadata
    assert any(key == "user-agent" and "my-agent" in value for key, value in metadata)
    assert set(tracing.trace_context_to_metadata(trace).items()) <= set(metadata)


@pytest.mark.parametrize("target, secure", [
    ("https://localhost:9", False), (" https://localhost:9", False), ("http://localhost:9", True),
    (" http://localhost:9", True),
])
def test_a_prefix_that_contradicts_secure_is_an_error(target, secure):
    with pytest.raises(ValueError, match="asks for (TLS|plaintext), but secure="):
        channel_with_interceptors(target, secure=secure)


class _RecordingHttpProxy:
    """Opens every tunnel to one port, whatever host is asked for, and records what passes."""

    def __init__(self, port):
        self.received = b""
        self._port = port
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.address = "http://127.0.0.1:%d" % self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._tunnel, args=(client,), daemon=True).start()

    def _tunnel(self, client):
        request = b""
        while b"\r\n\r\n" not in request:
            data = client.recv(4096)
            if not data:
                client.close()
                return
            request += data
        client.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        with client, socket.create_connection(("127.0.0.1", self._port)) as server:
            threading.Thread(target=self._answer, args=(server, client), daemon=True).start()
            try:
                while data := client.recv(65536):
                    self.received += data
                    server.sendall(data)
            except OSError:
                pass

    def _answer(self, server, client):
        try:
            while data := server.recv(65536):
                client.sendall(data)
        except OSError:
            pass

    def close(self):
        self._listener.close()


@pytest.mark.parametrize("prefix", ["", "https://"])
def test_the_echo_agent_sends_no_plaintext_to_an_https_address(server_port, prefix):
    proxy = _RecordingHttpProxy(server_port)
    sdk = Path(__file__).resolve().parents[1]
    environment = {
        key: value for key, value in os.environ.items() if key.lower() not in ("no_proxy", "no_grpc_proxy")
    }
    environment |= {"grpc_proxy": proxy.address, "http_proxy": proxy.address, "PYTHONPATH": str(sdk)}
    address = f"{prefix}agents.invalid:50051"
    result = subprocess.run(
        [sys.executable, str(sdk / "examples" / "echo_agent.py"), "--agent-id", "agent-in-clear-text",
         "--router", address, "--registry", address],
        env=environment, capture_output=True, text=True, timeout=60,
    )
    proxy.close()
    # Without the prefix, the test shows that the proxy sees what an agent sends.
    assert (b"agent-in-clear-text" in proxy.received) == (prefix == ""), result.stderr
    assert ("asks for TLS" in result.stderr) == (prefix == "https://")


def test_the_examples_refuse_an_address_that_asks_for_tls(monkeypatch):
    # grpc.insecure_channel would send plaintext if an HTTP proxy opens the tunnel.
    examples = Path(__file__).resolve().parents[1] / "examples"
    echo_agent = runpy.run_path(str(examples / "echo_agent.py"))
    test_client = runpy.run_path(str(examples / "test_client.py"))
    demo = runpy.run_path(str(examples.parent / "reference-services" / "sw4rm_multi_agent.py"))
    address = " https://127.0.0.1:9"
    monkeypatch.setattr(sys, "argv", ["echo_agent.py", "--router", address])
    for connect in (
        echo_agent["main"],
        lambda: test_client["TestClient"](address),
        lambda: asyncio.run(demo["SW4RMOrchestrator"]("", router_addr=address)._create_grpc_clients()),
    ):
        with pytest.raises(ValueError, match="asks for TLS"):
            connect()


def test_default_user_agent_names_the_package_version():
    from sw4rm import __version__

    metadata = dict(CorrelationIdClientInterceptor()._metadata())
    assert metadata["user-agent"] == f"sw4rm-protocol-sdk/{__version__}"


class _SilentProxy:
    """Forwards to a port until ``silent`` is set. Then it drops everything."""

    def __init__(self, port):
        self.silent = threading.Event()
        self._port = port
        self._sockets = [socket.create_server(("127.0.0.1", 0))]
        self.address = "127.0.0.1:%d" % self._sockets[0].getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                client, _ = self._sockets[0].accept()
            except OSError:
                return
            server = socket.create_connection(("127.0.0.1", self._port))
            self._sockets += [client, server]
            for ends in ((client, server), (server, client)):
                threading.Thread(target=self._pump, args=ends, daemon=True).start()

    def _pump(self, source, target):
        try:
            while data := source.recv(65536):
                if not self.silent.is_set():
                    target.sendall(data)
        except OSError:
            pass

    def close(self):
        for item in self._sockets:
            item.close()


def test_a_stream_on_a_dead_connection_fails(monkeypatch):
    monkeypatch.setattr("sw4rm.interceptors._KEEPALIVE_TIMEOUT_MS", 1000)
    stop = threading.Event()

    def idle(request, context):
        context.send_initial_metadata(())
        stop.wait(60)
        yield b""

    server = grpc.server(futures.ThreadPoolExecutor(1))
    server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler(
        "sw4rm.router.RouterService", {"StreamIncoming": grpc.unary_stream_rpc_method_handler(idle)}
    ),))
    proxy = _SilentProxy(server.add_insecure_port("127.0.0.1:0"))
    server.start()
    config = AgentConfig(stream_keepalive_s=1)
    channel = channel_with_interceptors(
        proxy.address, stream_keepalive_s=config.stream_keepalive_s
    )
    stream = RouterClient(channel).stream_incoming("a")
    timer = threading.Timer(30, stream.cancel)  # ends the test without the fix
    try:
        stream.initial_metadata()
        proxy.silent.set()
        timer.start()
        with pytest.raises(RPCError) as caught:
            next(stream)
        assert caught.value.status_code == "UNAVAILABLE"
    finally:
        timer.cancel()
        stop.set()
        channel.close()
        proxy.close()
        server.stop(None)


def test_the_default_keepalive_respects_the_limit_of_grpc_servers(monkeypatch):
    seen = {}
    monkeypatch.setattr(grpc, "insecure_channel", lambda target, options: seen.update(options))
    channel_with_interceptors("localhost:9")
    assert seen["grpc.keepalive_time_ms"] == AgentConfig().stream_keepalive_s * 1000 == 310_000
    assert seen["grpc.keepalive_timeout_ms"] == seen["grpc.http2.ping_timeout_ms"] == 20_000
