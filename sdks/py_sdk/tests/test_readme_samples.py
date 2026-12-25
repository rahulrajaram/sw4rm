"""Every Python sample in the SDK's README runs as written, in order."""
from __future__ import annotations

import re
import sys
from concurrent import futures
from importlib import import_module
from pathlib import Path

import grpc
import pytest

from sw4rm.clients.protocol_methods import PROTOCOL_METHODS

README = Path(__file__).resolve().parents[1] / "README.md"


def samples():
    text = README.read_text(encoding="utf-8")
    for match in re.finditer(r"^```python\n(.*?)^```", text, re.M | re.S):
        line = text.count("\n", 0, match.start()) + 2
        heading = re.findall(r"^#+ (.*)", text[: match.start()], re.M)[-1]
        yield pytest.param(line, match.group(1), id=heading)


class AnyService(grpc.GenericRpcHandler):
    """Answers every SW4RM call with an empty response that reports success."""

    def __init__(self):
        self.requests = []

    def service(self, details):
        package, name = details.method[1:].split("/")
        module, _, streaming = PROTOCOL_METHODS[details.method]
        descriptor = import_module(f"sw4rm.protos.{module}_pb2").DESCRIPTOR
        method = descriptor.services_by_name[package.rsplit(".", 1)[1]].methods_by_name[name]

        def answer(request, context):
            self.requests.append((name, request))
            response = method.output_type._concrete_class()
            if "msg" in response.DESCRIPTOR.fields_by_name:
                response.msg.payload = b'{"to": "my-agent"}'
            for field in ("ok", "accepted", "success", "final"):
                if field in response.DESCRIPTOR.fields_by_name:
                    setattr(response, field, True)
            return response

        def stream(request, context):
            yield answer(request, context)

        def load(data):
            return method.input_type._concrete_class.FromString(data)

        def dump(message):
            return message.SerializeToString()

        if streaming:
            return grpc.unary_stream_rpc_method_handler(stream, load, dump)
        return grpc.unary_unary_rpc_method_handler(answer, load, dump)


@pytest.fixture
def service(monkeypatch):
    handler = AnyService()
    server = grpc.server(futures.ThreadPoolExecutor(4))
    server.add_generic_rpc_handlers((handler,))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    connect = grpc.insecure_channel
    monkeypatch.setattr(grpc, "insecure_channel", lambda address, **options: connect(f"127.0.0.1:{port}"))
    yield handler
    server.stop(None).wait()


@pytest.fixture
def home(monkeypatch, tmp_path):
    """Samples write only here, and find provider keys that are no real ones."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.delenv("LLM_CLIENT_TYPE", raising=False)


@pytest.mark.parametrize("line, code", samples())
def test_sample(line, code, service, home, monkeypatch):
    if "groq" in code or "anthropic" in code:
        pytest.importorskip("groq")
        pytest.importorskip("anthropic")
        monkeypatch.setattr("sw4rm.llm.groq.GroqClient.query", _answer)
    # Keep the line numbers of the README in tracebacks.
    exec(compile("\n" * (line - 1) + code, str(README), "exec"), {"__name__": "__main__"})


async def _answer(self, prompt, **options):
    from sw4rm.llm.client import LLMResponse

    return LLMResponse(content="ok", model="m", usage={"input_tokens": 1, "output_tokens": 1})


def test_a_failing_handler_leaves_its_message_and_continues(service, home, capsys):
    """The quick start acknowledges a message only once it is dealt with."""
    code = next(p.values[1] for p in samples() if p.id == "Quick Start")
    failing = code.replace('print("Working on", payload)', 'raise ValueError("no")')
    assert failing != code
    exec(failing, {"__name__": "__main__"})
    assert "ValueError('no')" in capsys.readouterr().out
    assert "AckDelivery" not in [name for name, _ in service.requests]


def test_the_quick_start_explains_a_missing_server(home):
    code = next(p.values[1] for p in samples() if p.id == "Quick Start")
    unused = "127.0.0.1:1"
    with pytest.raises(SystemExit, match="Lost the services"):
        exec(code.replace("localhost:50051", unused).replace("localhost:50052", unused), {})
