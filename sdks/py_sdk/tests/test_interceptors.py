from concurrent import futures

import grpc  # type: ignore
import pytest
from unittest.mock import patch
from sw4rm import tracing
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


@pytest.mark.parametrize("target, secure", [("https://localhost:9", False), ("http://localhost:9", True)])
def test_a_prefix_that_contradicts_secure_is_an_error(target, secure):
    with pytest.raises(ValueError):
        channel_with_interceptors(target, secure=secure)
