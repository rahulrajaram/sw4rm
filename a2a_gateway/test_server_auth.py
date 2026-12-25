"""Regression tests for A2A gateway authentication and identity repair.

Covers the campaign's Slice B R1 findings:
- unauthenticated POST must be rejected with 401 before any dispatch
- caller-supplied `sw4rm.sender` metadata must not set the envelope
  producer_id (server-derived identity only)
- oversized Content-Length must be rejected with 413 before reading the body
"""
from __future__ import annotations

import http.client
import json
import socket
import unittest
from unittest import mock

from a2a_gateway import server as server_module
from a2a_gateway.adapter import A2AToSW4RMAdapter
from a2a_gateway.server import (
    MAX_BODY_BYTES,
    A2AHTTPHandler,
    make_http_handler,
    resolve_subject,
    start_http_server,
)


class _FakeTaskStore:
    """Minimal task store so the adapter can create tasks without state."""

    def create_task(self, target_agent_id, message, context_id=None):
        return {"id": "task-1", "status": "SUBMITTED"}

    def update_state(self, task_id, state, message=None):
        return None


class _RecordingRouter:
    def __init__(self):
        self.envelopes = []

    def send_message(self, envelope):
        self.envelopes.append(envelope)
        return {"accepted": True}


def _make_adapter():
    adapter = mock.create_autospec(A2AToSW4RMAdapter, instance=True)
    adapter.captured = []

    def real_send_message(message, target_agent_id, context_id=None, producer_id="a2a-gateway"):
        from a2a_gateway.adapter import a2a_message_to_sw4rm_envelope

        envelope = a2a_message_to_sw4rm_envelope(
            message=message,
            target_agent_id=target_agent_id,
            task_id="task-1",
            producer_id=producer_id,
        )
        adapter.captured.append(envelope)
        return {"id": "task-1", "status": "SUBMITTED"}

    adapter.send_message.side_effect = real_send_message
    adapter.get_agent_card.return_value = {"name": "a2a-gateway"}
    return adapter


def _post(handler_cls, port, body: bytes, headers: dict, path: str = "/") -> tuple[int, dict, _RecordingRouter]:
    import json as jsonlib
    import urllib.request
    from urllib.error import HTTPError

    router = _RecordingRouter()
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=body, headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            status, payload = response.status, jsonlib.loads(response.read())
    except HTTPError as error:
        status, payload = error.code, jsonlib.loads(error.read())
    return status, payload, router


class ResolveSubjectTests(unittest.TestCase):
    def test_valid_token_maps_to_subject(self):
        tokens = {"secret-token": "caller-a"}
        self.assertEqual(resolve_subject("Bearer secret-token", tokens), "caller-a")

    def test_missing_or_malformed_header_is_unauthenticated(self):
        tokens = {"secret-token": "caller-a"}
        self.assertIsNone(resolve_subject(None, tokens))
        self.assertIsNone(resolve_subject("Basic abc", tokens))
        self.assertIsNone(resolve_subject("Bearer ", tokens))

    def test_unknown_token_is_unauthenticated(self):
        self.assertIsNone(resolve_subject("Bearer nope", {"secret": "caller-a"}))

    def test_no_tokens_configured_rejects_everything(self):
        self.assertIsNone(resolve_subject("Bearer anything", None))

    def test_non_ascii_tokens_compare_as_the_bytes_sent(self):
        # http.server hands over the UTF-8 bytes decoded as ISO-8859-1. The
        # last byte of "\u00e0" is 0xA0, which str.strip() treats as a space.
        for token in ("caf\u00e9", "voil\u00e0"):
            header = "Bearer " + token.encode("utf-8").decode("latin-1")
            self.assertEqual(resolve_subject(header, {token: "caller-a"}), "caller-a")
        self.assertIsNone(resolve_subject("Bearer \xff", {"secret": "caller-a"}))
        self.assertIsNone(resolve_subject("Bearer nope", {"caf\u00e9": "caller-a"}))


class GatewayAuthTests(unittest.TestCase):
    """End-to-end HTTP tests against a real loopback server."""

    def setUp(self):
        self.adapter = _make_adapter()
        self.tokens = {"test-token": "authenticated-caller"}
        self.server = start_http_server(
            self.adapter, port=0, host="127.0.0.1", auth_tokens=self.tokens,
        )
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _send_message_body(self, spoofed_sender: bool = True) -> bytes:
        import json as jsonlib

        metadata = {"sw4rm.target_agent": "victim-agent"}
        if spoofed_sender:
            metadata["sw4rm.sender"] = "trusted-agent-1"
        message = {"role": "user", "parts": [{"text": {"text": "hi"}}], "metadata": metadata}
        return jsonlib.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "SendMessage",
            "params": {"message": message},
        }).encode()

    def test_unauthenticated_post_returns_401_and_never_dispatches(self):
        status, payload, _ = _post(A2AHTTPHandler, self.port, self._send_message_body(), {})
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["code"], -32000)
        self.adapter.send_message.assert_not_called()

    def test_wrong_token_returns_401(self):
        status, payload, _ = _post(
            A2AHTTPHandler, self.port, self._send_message_body(),
            {"Authorization": "Bearer wrong-token"},
        )
        self.assertEqual(status, 401)
        self.adapter.send_message.assert_not_called()

    def test_non_ascii_token_returns_401(self):
        status, _, _ = _post(
            A2AHTTPHandler, self.port, self._send_message_body(),
            {"Authorization": "Bearer \xff"},
        )
        self.assertEqual(status, 401)
        self.adapter.send_message.assert_not_called()

    def test_origin_and_host_are_not_checked_when_tokens_are_configured(self):
        status, _, _ = _post(
            A2AHTTPHandler, self.port, self._send_message_body(),
            {"Authorization": "Bearer test-token", "Host": "gateway.example",
             "Origin": "https://app.example"},
        )
        self.assertEqual(status, 200)

    def test_authenticated_caller_cannot_spoof_producer_identity(self):
        status, payload, _ = _post(
            A2AHTTPHandler, self.port, self._send_message_body(),
            {"Authorization": "Bearer test-token"},
        )
        self.assertEqual(status, 200)
        self.adapter.send_message.assert_called_once()
        kwargs = self.adapter.send_message.call_args.kwargs
        self.assertEqual(kwargs["producer_id"], "authenticated-caller")
        # The spoofed sw4rm.sender metadata must not reach the envelope.
        self.assertEqual(self.adapter.captured[0]["producer_id"], "authenticated-caller")

    def _error_code(self, body: bytes) -> int:
        """Post a raw body; the response must be HTTP 200 with a JSON-RPC error."""
        status, payload, _ = _post(
            A2AHTTPHandler, self.port, body, {"Authorization": "Bearer test-token"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["jsonrpc"], "2.0")
        return payload["error"]["code"]

    def test_malformed_bodies_get_a_json_rpc_error(self):
        cases = {
            b"\xff": -32700,
            b'{"jsonrpc":"2.0","method":"\xff","id":1}': -32700,
            '{"jsonrpc":"2.0"}'.encode("utf-16"): -32700,
            b"[" * 200_000: -32700,
            b"1": -32600,
            b"null": -32600,
            b'"text"': -32600,
            b"[]": -32600,
            b'[{"jsonrpc":"2.0","method":"GetAgentCard","id":1}]': -32600,
        }
        for body, code in cases.items():
            with self.subTest(body=body[:40]):
                self.assertEqual(self._error_code(body), code)

    def test_params_of_the_wrong_type_are_invalid(self):
        cases = [("GetAgentCard", params) for params in ([], [1], "text", 1, None)] + [
            ("SendMessage", {"message": []}),
            ("SendMessage", {"message": {"metadata": "text"}}),
            ("SendMessage", {"message": {"metadata": {"sw4rm.target_agent": 1}}}),
            ("GetTask", {"task_id": ["a"]}),
            ("CancelTask", {"task_id": {}}),
        ]
        for method, params in cases:
            with self.subTest(method=method, params=params):
                body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                self.assertEqual(self._error_code(body.encode()), -32602)
        self.adapter.send_message.assert_not_called()

    def test_adapter_failure_is_an_internal_error_without_details(self):
        self.adapter.get_agent_card.side_effect = RuntimeError("private detail")
        body = b'{"jsonrpc":"2.0","method":"GetAgentCard","id":7}'
        with self.assertLogs("a2a-gateway", "ERROR"):
            status, payload, _ = _post(
                A2AHTTPHandler, self.port, body, {"Authorization": "Bearer test-token"},
            )
        self.assertEqual((status, payload["id"], payload["error"]["code"]), (200, 7, -32603))
        self.assertNotIn("private detail", json.dumps(payload))

    def test_oversized_content_length_returns_413_without_reading_body(self):
        # Raw socket: urllib would overwrite the Content-Length header from
        # the actual body size, and we need a declared size above the cap.
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        try:
            request = (
                f"POST / HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                f"Authorization: Bearer test-token\r\n"
                f"Content-Length: {MAX_BODY_BYTES + 1}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode()
            sock.sendall(request)
            response = b""
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                response += chunk
        finally:
            sock.close()
        self.assertIn(b" 413 ", response.split(b"\r\n")[0], response[:80])
        self.assertIn(b"exceeds", response)

    def test_single_token_env_maps_to_default_producer(self):
        with mock.patch.dict("os.environ", {"A2A_API_KEY": "env-key"}, clear=True):
            tokens = server_module.load_auth_tokens()
        self.assertEqual(tokens, {"env-key": "a2a-gateway"})


class LocalWithoutTokensTests(unittest.TestCase):
    """Loopback bind with no tokens: local tools work, web pages do not."""

    def setUp(self):
        self.adapter = _make_adapter()
        self.server = start_http_server(self.adapter, port=0)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def _request(self, method: str, path: str, headers: list[tuple[str, str]]) -> int:
        body = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "SendMessage",
            "params": {"message": {"parts": [], "metadata": {
                "sw4rm.target_agent": "agent", "sw4rm.sender": "spoofed"}}},
        }).encode() if method == "POST" else b""
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.putrequest(method, path, skip_host=True)
            for name, value in headers:
                connection.putheader(name, value)
            connection.putheader("Content-Length", str(len(body)))
            connection.endheaders(body)
            return connection.getresponse().status
        finally:
            connection.close()

    def test_local_post_is_accepted_as_the_default_producer(self):
        for host in ("localhost", f"127.0.0.1:{self.port}", "[::1]:8080"):
            with self.subTest(host=host):
                self.assertEqual(self._request("POST", "/", [("Host", host)]), 200)
        self.assertEqual(
            {envelope["producer_id"] for envelope in self.adapter.captured}, {"a2a-gateway"},
        )

    def test_requests_a_web_page_could_send_are_forbidden(self):
        cases = {
            "cross-site": [("Host", "localhost"), ("Origin", "https://evil.example")],
            "opaque origin": [("Host", "localhost"), ("Origin", "null")],
            "rebound name": [("Host", f"evil.example:{self.port}")],
            "lookalike name": [("Host", "localhost.evil.example")],
            "bad host": [("Host", "localhost:80:80")],
            "two hosts": [("Host", "localhost"), ("Host", "evil.example")],
            "no host": [],
        }
        for method, path in (("POST", "/"), ("GET", "/.well-known/agent.json")):
            for name, headers in cases.items():
                with self.subTest(method=method, case=name):
                    self.assertEqual(self._request(method, path, headers), 403)
        self.adapter.send_message.assert_not_called()
        self.adapter.get_agent_card.assert_not_called()

    def test_handler_without_tokens_is_closed_unless_opted_in(self):
        self.assertFalse(make_http_handler(self.adapter).allow_anonymous)


class AuthTokenConfigTests(unittest.TestCase):
    def test_empty_token_map_is_an_error(self):
        with mock.patch.dict("os.environ", {"A2A_AUTH_TOKENS": "{}"}, clear=True):
            with self.assertRaises(ValueError):
                server_module.load_auth_tokens()


def _ipv6_loopback_available() -> bool:
    try:
        with socket.socket(socket.AF_INET6) as probe:
            probe.bind(("::1", 0))
        return True
    except OSError:
        return False


class LoopbackHostTests(unittest.TestCase):
    def test_only_real_loopback_addresses_are_loopback(self):
        for host in ("127.0.0.1", "127.0.0.2", "localhost", "::1"):
            self.assertTrue(server_module.is_loopback(host), host)
        for host in ("lo", "", "0.0.0.0", "::", "192.0.2.1", "example.com"):
            self.assertFalse(server_module.is_loopback(host), host)

    @unittest.skipUnless(_ipv6_loopback_available(), "no IPv6 loopback on this machine")
    def test_ipv6_loopback_serves_requests(self):
        server = start_http_server(_make_adapter(), port=0, host="::1")
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        connection = http.client.HTTPConnection("::1", server.server_address[1], timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", "/.well-known/agent.json")
        self.assertEqual(connection.getresponse().status, 200)


class CardUrlTests(unittest.TestCase):
    def test_default_url_follows_the_bind_address(self):
        cases = {
            "127.0.0.1": "http://127.0.0.1:9000",
            "0.0.0.0": "http://localhost:9000",
            "::1": "http://[::1]:9000",
        }
        for host, url in cases.items():
            self.assertEqual(server_module.local_url(host, 9000), url)

    def _served_url(self, *args: str, **env: str) -> str | None:
        with mock.patch.dict("os.environ", env, clear=True), \
                mock.patch("sys.argv", ["server", *args]), \
                mock.patch("signal.signal"), \
                mock.patch.object(server_module.threading.Event, "wait"), \
                mock.patch.object(server_module, "serve", return_value=(None, mock.Mock())) as serve:
            server_module.main()
        return serve.call_args.kwargs["gateway_url"]

    def test_public_url_comes_from_the_option_then_the_environment(self):
        env = {"A2A_PUBLIC_URL": "https://env.example/a2a"}
        self.assertEqual(self._served_url(**env), "https://env.example/a2a")
        self.assertEqual(self._served_url("--public-url", "http://o.example", **env), "http://o.example")
        self.assertIsNone(self._served_url(A2A_PUBLIC_URL=""))

    def test_public_url_must_be_an_http_url(self):
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            self._served_url(A2A_PUBLIC_URL="gateway.example:8080")


class RefuseExternalBindTests(unittest.TestCase):
    def test_non_loopback_bind_without_tokens_is_refused(self):
        with self.assertRaises(SystemExit):
            start_http_server(_make_adapter(), port=0, host="0.0.0.0", auth_tokens=None)

    def test_non_loopback_bind_with_tokens_is_allowed(self):
        server = start_http_server(
            _make_adapter(), port=0, host="0.0.0.0", auth_tokens={"t": "s"},
        )
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    unittest.main()
