"""Malformed, slow and hostile clients against a real gateway socket."""
from __future__ import annotations

import http.client
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

from a2a_gateway import server as server_module
from a2a_gateway.adapter import A2AToSW4RMAdapter, a2a_message_to_sw4rm_envelope
from a2a_gateway.server import load_auth_tokens, resolve_subject, start_http_server

ROOT = Path(__file__).resolve().parents[1]
CARD = b'{"jsonrpc":"2.0","id":1,"method":"GetAgentCard"}'


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.setattr(server_module, "MAX_CONNECTIONS", 4)
    server = start_http_server(A2AToSW4RMAdapter(), port=0)
    yield server
    server.shutdown()
    server.server_close()


def _post(server, body: bytes, timeout: float = 30) -> tuple[int, dict]:
    connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=timeout)
    try:
        connection.request("POST", "/", body)
        response = connection.getresponse()
        return response.status, json.loads(
            response.read(), parse_constant=lambda name: pytest.fail(f"{name} is not JSON"))
    finally:
        connection.close()


def _open(server, data: bytes = b"") -> socket.socket:
    client = socket.create_connection(server.server_address[:2], timeout=30)
    client.sendall(data)
    return client


def _raw(server, data: bytes) -> bytes:
    with _open(server, data) as client:
        return client.makefile("rb").readline()


def _send(**message) -> bytes:
    message = {"metadata": {"sw4rm.target_agent": "agent"}, **message}
    return json.dumps({"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
                       "params": {"message": message}}).encode()


HEAD = b"POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: %d\r\n\r\n"


@pytest.mark.parametrize("start", [
    pytest.param(b"", id="idle"),
    pytest.param(b"POST / HTTP/1.1\r\nHost: loc", id="headers"),
    pytest.param(HEAD % 100 + b"{", id="body"),
])
def test_stalled_clients_give_up_their_connections(gateway, start):
    with mock.patch.object(gateway.RequestHandlerClass, "timeout", 0.5):
        stalled = [_open(gateway, start) for _ in range(4)]
        try:
            for client in stalled:
                client.makefile("rb").read()  # Until the gateway closes it.
            deadline = time.monotonic() + 30
            while gateway._open and time.monotonic() < deadline:
                time.sleep(0.01)
            status, answer = _post(gateway, CARD)
            assert (status, answer["result"]["name"]) == (200, "SW4RM Gateway")
        finally:
            for client in stalled:
                client.close()


def test_a_client_that_stops_sending_is_disconnected(gateway):
    with mock.patch.object(gateway.RequestHandlerClass, "timeout", 0.2):
        with _open(gateway) as idle:
            assert idle.recv(1) == b""
        assert b" 408 " in _raw(gateway, HEAD % 100 + b"{")


def test_a_full_gateway_refuses_clients_and_finishes_its_request_on_shutdown(caplog):
    adapter = mock.create_autospec(A2AToSW4RMAdapter, instance=True)
    working, release = threading.Event(), threading.Event()
    adapter.get_agent_card.side_effect = lambda **_: (
        working.set(), release.wait(30), {"name": "slow"})[-1]
    with mock.patch.object(server_module, "MAX_CONNECTIONS", 1):
        server = start_http_server(adapter, port=0)
        answers = []
        client = threading.Thread(target=lambda: answers.append(_post(server, CARD)))
        client.start()
        assert working.wait(30)
        with _open(server) as extra:
            assert extra.recv(1) == b""
        assert "Refused a connection" in caplog.text
        server.shutdown()
        threading.Timer(0.2, release.set).start()
        server.server_close()
    client.join(30)
    assert answers[0][1]["result"] == {"name": "slow"}


@pytest.mark.parametrize("length", [b"-1", b"abc", b"1_0", b"+5", b"9" * 5000])
def test_bad_content_length(gateway, length):
    head = b"POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: " + length + b"\r\n\r\n"
    assert b" 400 " in _raw(gateway, head)


def test_headers_are_limited_in_total(gateway):
    lines = b"".join(b"X-%d: %s\r\n" % (i, b"a" * 10_000) for i in range(7))
    assert b" 431 " in _raw(gateway, b"GET / HTTP/1.1\r\nHost: localhost\r\n" + lines + b"\r\n")


@pytest.mark.parametrize("body, code", [
    (b'{"jsonrpc":"2.0","id":NaN,"method":"GetAgentCard"}', -32700),
    (b'{"jsonrpc":"2.0","id":1e999,"method":"GetAgentCard"}', -32700),
    (b'{"jsonrpc":"2.0","id":-Infinity,"method":"GetAgentCard"}', -32700),
    (b'{"jsonrpc":"2.0","id":{"a":1},"method":"GetAgentCard"}', -32600),
    (b'{"jsonrpc":"2.0","id":true,"method":"GetAgentCard"}', -32600),
    (b'{"jsonrpc":"2.0","id":1,"method":["GetAgentCard"]}', -32600),
    (b'{"jsonrpc":"2.0","id":1}', -32600),
    (b'{"jsonrpc":"2.0","id":1,"method":"GetAgentCard","params":' + b"[" * 70 + b"]" * 70 + b"}",
     -32600),
    (_send(parts="text"), -32602),
    (_send(parts=["text"]), -32602),
    (_send(role=1), -32602),
])
def test_malformed_requests_get_a_valid_error(gateway, body, code):
    status, answer = _post(gateway, body)
    assert (status, answer["error"]["code"]) == (200, code)


@pytest.mark.parametrize("depth, code", [(64, None), (65, -32600)])
def test_nesting_limit(gateway, depth, code):
    params = b"[" * (depth - 1) + b"1" + b"]" * (depth - 1)
    body = b'{"jsonrpc":"2.0","id":1,"method":"GetAgentCard","params":{"x":%s}}' % params[1:-1]
    assert _post(gateway, body)[1].get("error", {}).get("code") == code


def test_null_fields_of_a_message_are_unset():
    envelope = a2a_message_to_sw4rm_envelope(
        {"role": None, "parts": None, "message_id": None}, "agent", "task")
    payload = json.loads(envelope["payload"])
    assert (payload["role"], payload["parts"], bool(payload["message_id"])) == ("user", [], True)


@pytest.mark.parametrize("agent_id", ["a" * 1000, "équipe/1", "a b", "工作", "x\ny"])
def test_unusual_agent_ids_are_passed_on_unchanged(gateway, agent_id):
    _, answer = _post(gateway, _send(metadata={"sw4rm.target_agent": agent_id}))
    assert answer["result"]["task"]["metadata"]["sw4rm.target_agent"] == agent_id


def test_log_lines_cannot_be_forged(gateway, caplog):
    caplog.set_level(logging.DEBUG, "a2a-gateway")
    _raw(gateway, b"GET /\x1b[31m\x0bfake HTTP/1.1\r\nHost: localhost\r\n\r\n")
    _post(gateway, b'{"jsonrpc":"2.0","id":1,"method":"x\\nERROR forged"}')
    assert caplog.messages
    assert all(message.isprintable() for message in caplog.messages)


def test_the_bearer_scheme_is_case_insensitive():
    for scheme in ("Bearer", "bearer", "BEARER"):
        assert resolve_subject(f"{scheme} token", {"token": "caller"}) == "caller"
    assert resolve_subject("Bearertoken", {"token": "caller"}) is None


@pytest.mark.parametrize("env", [
    {"A2A_API_KEY": "   "},
    {"A2A_API_KEY": "s3cret\n"},
    {"A2A_AUTH_TOKENS": '{"": "caller"}'},
    {"A2A_AUTH_TOKENS": '{"s3cret": ""}'},
    {"A2A_AUTH_TOKENS": "s3cret"},
])
def test_unusable_tokens_are_refused_without_showing_them(env):
    with mock.patch.dict("os.environ", env, clear=True), pytest.raises(ValueError) as error:
        load_auth_tokens()
    assert next(iter(env)) in str(error.value)
    assert "s3cret" not in str(error.value)


def _start(*args: str, **env: str) -> subprocess.CompletedProcess:
    base = {k: v for k, v in os.environ.items() if not k.startswith("A2A_")}
    return subprocess.run([sys.executable, "-m", "a2a_gateway.server", *args], cwd=ROOT,
                          env={**base, **env}, capture_output=True, text=True, timeout=120)


def test_start_up_errors_name_the_setting_and_have_no_traceback():
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = str(taken.getsockname()[1])
        cases = [
            (_start("--http-port", port), [port, "--http-port"]),
            (_start("--port", "50054"), ["50054", "--http-port"]),
            (_start(A2A_AUTH_TOKENS="s3cret"), ["A2A_AUTH_TOKENS"]),
        ]
    for result, expected in cases:
        assert result.returncode != 0
        assert "Traceback" not in result.stderr
        assert "s3cret" not in result.stderr
        for text in expected:
            assert text in result.stderr
