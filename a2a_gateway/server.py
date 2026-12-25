"""A2A Gateway Server — exposes SW4RM agents via A2A protocol.

Usage:
    python -m a2a_gateway.server [--http-port 8080] [--public-url URL] \
        [--registry localhost:50052] [--router localhost:50051]

This serves .well-known/agent.json and JSON-RPC 2.0 over HTTP (port 8080).
"""

import argparse
import contextlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import signal
import socket
import threading
from collections.abc import Iterator
from http.client import LineTooLong
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from typing import NamedTuple
from urllib.parse import urlsplit

import grpc

# SW4RM SDK imports
from sw4rm.clients.registry import RegistryClient
from sw4rm.clients.router import RouterClient
from sw4rm.clients.scheduler import SchedulerClient
from sw4rm.interceptors import channel_with_interceptors

from a2a_gateway.adapter import A2AToSW4RMAdapter, TaskStoreFull, printable
from a2a_gateway.agent_card import DEFAULT_GATEWAY_URL
from a2a_gateway.inbox import RouterInbox

logger = logging.getLogger("a2a-gateway")


# --- HTTP / JSON-RPC 2.0 Handler ---

# Larger requests are rejected with 413 before any body bytes are read. A SW4RM
# envelope is limited to 4 MiB as well, so a larger body could not be routed.
MAX_BODY_BYTES = 4 * 1024 * 1024

# All request headers together. http.server alone would allow 6.5 MB.
MAX_HEADER_BYTES = 64 * 1024

# Deeper JSON is refused, so that no later step can run out of stack.
MAX_JSON_DEPTH = 64

# Open connections. Each has a thread and may hold one body.
MAX_CONNECTIONS = 100

# How long a client may pause while it sends a request or reads the answer.
CLIENT_TIMEOUT_S = 10.0

# How long a stopping gateway waits for open connections. Docker kills a
# container 10 s after it asked it to stop.
DRAIN_TIMEOUT_S = 8.0

# The longest wait for one answer from a SW4RM service.
RPC_TIMEOUT_S = 10.0

# Token -> authenticated subject. The gateway derives the SW4RM producer
# identity from the authenticated subject; callers cannot set it.
DEFAULT_PRODUCER_ID = "a2a-gateway"


def resolve_subject(
    auth_header: str | None,
    auth_tokens: dict[str, str] | None,
) -> str | None:
    """Resolve the authenticated subject from an Authorization header.

    ``auth_tokens`` maps bearer tokens to subjects. A single-token setup
    (``A2A_API_KEY``) maps to DEFAULT_PRODUCER_ID. Returns None when the
    header is missing or the token is unknown. Comparison is constant-time.

    http.server decodes headers as ISO-8859-1, so encoding the token the same
    way recovers the bytes the client sent.
    """
    scheme, _, credentials = (auth_header or "").partition(" ")
    if scheme.lower() != "bearer":  # Scheme names are case-insensitive.
        return None
    # Only strip HTTP whitespace: a bare strip() also removes bytes such as
    # 0xA0, which can end a UTF-8 token.
    token = credentials.strip(" \t").encode("latin-1")
    if not token or not auth_tokens:
        return None
    for candidate, subject in auth_tokens.items():
        if hmac.compare_digest(candidate.encode("utf-8", "surrogateescape"), token):
            return subject
    return None


def _too_deep(value) -> bool:
    level = [value]
    for _ in range(MAX_JSON_DEPTH):
        level = [
            child for item in level if isinstance(item, (dict, list))
            for child in (item.values() if isinstance(item, dict) else item)
        ]
        if not level:
            return False
    return any(isinstance(item, (dict, list)) for item in level)


def _no_constant(name: str):
    raise ValueError(f"{name} is not JSON")


def _finite(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("number out of range")
    return number


class _LimitedHeaders:
    """Reads the header lines of one request, up to MAX_HEADER_BYTES in all."""

    def __init__(self, stream):
        self._stream = stream
        self._left = MAX_HEADER_BYTES

    def readline(self, limit: int = -1) -> bytes:
        line = self._stream.readline(limit)
        self._left -= len(line)
        if self._left < 0:
            raise LineTooLong("headers")  # http.server answers 431.
        return line


class A2AHTTPHandler(BaseHTTPRequestHandler):
    """HTTP handler serving .well-known/agent.json and JSON-RPC 2.0.

    Endpoints:
        GET  /.well-known/agent.json  → Agent Card JSON
        GET  /healthz                 → 200 while the router's streams are open, else 503
        POST /                        → JSON-RPC 2.0 dispatch
    """

    # Set by the factory; shared across all requests
    adapter: A2AToSW4RMAdapter = None  # type: ignore[assignment]
    auth_tokens: dict[str, str] | None = None
    # Only start_http_server sets this, for a loopback bind without tokens.
    allow_anonymous: bool = False

    timeout = CLIENT_TIMEOUT_S

    def log_message(self, format, *args):
        logger.debug("HTTP %s", printable(format % args))

    def parse_request(self) -> bool:
        stream = self.rfile
        self.rfile = _LimitedHeaders(stream)
        try:
            return super().parse_request()
        finally:
            self.rfile = stream

    def _send_json(self, status: int, body: dict) -> None:
        payload = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _reject_browser_request(self) -> bool:
        """Without tokens, refuse requests a web page could have caused.

        Browsers send Origin on cross-site POSTs. A DNS-rebinding page is
        same-origin, but its Host header still names the attacker's domain.
        """
        if not self.allow_anonymous:
            return False
        hosts = self.headers.get_all("Host", [])
        if (
            self.headers.get("Origin") is None
            and len(hosts) == 1
            and is_loopback_host_header(hosts[0])
        ):
            return False
        self._send_json(403, {
            "error": "Forbidden: without bearer tokens the gateway only accepts "
                     "requests with a loopback Host and no Origin header",
        })
        return True

    def _authenticate(self) -> str | None:
        if self.allow_anonymous:
            return DEFAULT_PRODUCER_ID
        return resolve_subject(self.headers.get("Authorization"), self.auth_tokens)

    def do_GET(self):
        if self._reject_browser_request():
            return
        if self.path == "/.well-known/agent.json":
            card = self.adapter.get_agent_card()
            self._send_json(200, card)
        elif self.path == "/healthz":
            inbox = self.adapter.inbox
            if inbox is not None and inbox.healthy():
                self._send_json(200, {"status": "ok"})
            else:
                self._send_json(503, {"status": "the SW4RM router is not connected"})
        else:
            self._send_json(404, {"error": "Not Found"})

    def do_POST(self):
        if self._reject_browser_request():
            return
        if self.path != "/":
            self._send_json(404, {"error": "Not Found"})
            return

        # Authenticate before reading or dispatching anything.
        subject = self._authenticate()
        if subject is None:
            self.send_response(401)
            self.send_header("WWW-Authenticate", "Bearer")
            self.send_header("Content-Type", "application/json")
            body = json.dumps(_jsonrpc_error(
                None, -32000, "Unauthorized: missing or invalid bearer token",
            )).encode("utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        # Read body
        raw_length = self.headers.get("Content-Length", "0").strip()
        if not re.fullmatch(r"[0-9]{1,20}", raw_length):
            self._send_json(400, {"error": "Invalid Content-Length header"})
            return
        content_length = int(raw_length)
        if content_length > MAX_BODY_BYTES:
            self._send_json(413, {"error": f"Request body exceeds {MAX_BODY_BYTES} bytes"})
            return
        if content_length == 0:
            self._send_json(200, _jsonrpc_error(
                None, -32700, "Parse error: empty body",
            ))
            return

        try:
            raw = self.rfile.read(content_length)
        except TimeoutError:
            self._send_json(408, {"error": "The request body did not arrive in time"})
            return
        if len(raw) != content_length:
            return  # The client left.
        try:
            # Decode here: json.loads(bytes) would also accept UTF-16 and UTF-32.
            request = json.loads(
                raw.decode("utf-8-sig"), parse_constant=_no_constant, parse_float=_finite,
            )
        except (ValueError, RecursionError):  # Bad UTF-8, bad JSON or too deeply nested.
            self._send_json(200, _jsonrpc_error(
                None, -32700, "Parse error: invalid JSON",
            ))
            return
        if _too_deep(request):
            self._send_json(200, _jsonrpc_error(
                None, -32600, f"Invalid Request: nested deeper than {MAX_JSON_DEPTH} levels",
            ))
            return

        # Validate JSON-RPC envelope
        if isinstance(request, list):
            self._send_json(200, _jsonrpc_error(
                None, -32600, "Invalid Request: batch requests are not supported",
            ))
            return
        req_id = request.get("id") if isinstance(request, dict) else None
        if isinstance(req_id, bool) or not isinstance(req_id, (str, int, float, type(None))):
            self._send_json(200, _jsonrpc_error(
                None, -32600, "Invalid Request: id must be a string, a number or null",
            ))
            return
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            self._send_json(200, _jsonrpc_error(
                req_id, -32600, "Invalid Request: missing jsonrpc 2.0",
            ))
            return
        method = request.get("method")
        if not isinstance(method, str):
            self._send_json(200, _jsonrpc_error(
                req_id, -32600, "Invalid Request: method must be a string",
            ))
            return
        params = request.get("params", {})

        try:
            result = _dispatch(self.adapter, method, params, producer_id=subject)
        except InvalidParams as error:
            self._send_json(200, _jsonrpc_error(req_id, -32602, f"Invalid params: {error}"))
            return
        except TaskStoreFull as error:
            self._send_json(503, _jsonrpc_error(req_id, -32603, f"Try again later: {error}"))
            return
        except Exception:
            logger.exception("A2A method %s failed", printable(method))
            self._send_json(200, _jsonrpc_error(req_id, -32603, "Internal error"))
            return
        if result is None:
            self._send_json(200, _jsonrpc_error(
                req_id, -32601, f"Method not found: {printable(method, 100)}",
            ))
            return

        self._send_json(200, {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": result,
        })


def _jsonrpc_error(req_id, code: int, message: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


class InvalidParams(ValueError):
    """A JSON-RPC parameter has the wrong type."""


def _param(params: dict, name: str, kind: type, default=None):
    """Read an optional parameter; a present value must have the given type."""
    value = params.get(name)
    if value is None:
        return default
    if not isinstance(value, kind):
        raise InvalidParams(f"{name} must be {_KIND_NAMES[kind]}")
    return value


_KIND_NAMES = {dict: "an object", list: "an array", str: "a string"}


def _dispatch(
    adapter: A2AToSW4RMAdapter,
    method: str,
    params: dict,
    producer_id: str = DEFAULT_PRODUCER_ID,
):
    """Dispatch a JSON-RPC method to the adapter. Returns None for unknown methods.

    ``producer_id`` is the authenticated subject supplied by the server;
    caller-supplied metadata never chooses the SW4RM producer identity.
    Raises InvalidParams when a parameter has the wrong type.
    """
    if not isinstance(params, dict):
        raise InvalidParams("params must be an object")

    if method == "SendMessage":
        message = _param(params, "message", dict, {})
        metadata = _param(message, "metadata", dict, {})
        target_agent = _param(metadata, "sw4rm.target_agent", str)
        if not target_agent:
            return {"error": "Missing sw4rm.target_agent in message metadata"}
        _param(message, "role", str)
        _param(message, "message_id", str)
        if not all(isinstance(part, dict) for part in _param(message, "parts", list, [])):
            raise InvalidParams("each part must be an object")
        task = adapter.send_message(
            message=message,
            target_agent_id=target_agent,
            context_id=_param(message, "context_id", str),
            producer_id=producer_id,
        )
        return {"task": task}

    if method == "GetTask":
        task_id = _param(params, "task_id", str)
        if not task_id:
            return {"error": "task_id is required"}
        task = adapter.get_task(task_id)
        if task is None:
            return {"error": f"Task {task_id} not found"}
        return {"task": task}

    if method == "CancelTask":
        task_id = _param(params, "task_id", str)
        if not task_id:
            return {"error": "task_id is required"}
        task = adapter.cancel_task(task_id)
        if task is None:
            return {"error": f"Task {task_id} not found"}
        return {"task": task}

    if method == "GetAgentCard":
        agent_id = _param(params, "agent_id", str)
        return adapter.get_agent_card(agent_id=agent_id)

    return None  # Unknown method


def make_http_handler(
    adapter: A2AToSW4RMAdapter,
    auth_tokens: dict[str, str] | None = None,
    allow_anonymous: bool = False,
):
    """Create an A2AHTTPHandler class bound to the given adapter."""

    class BoundHandler(A2AHTTPHandler):
        pass

    BoundHandler.adapter = adapter
    BoundHandler.auth_tokens = auth_tokens
    BoundHandler.allow_anonymous = allow_anonymous
    return BoundHandler


def load_auth_tokens() -> dict[str, str] | None:
    """Load bearer tokens from the environment.

    ``A2A_AUTH_TOKENS`` is a JSON object mapping tokens to authenticated
    subjects (the subject becomes the SW4RM producer identity for calls
    authenticated with that token). ``A2A_API_KEY`` is the simple form: one
    token mapping to DEFAULT_PRODUCER_ID. Returns None when neither is set.
    """
    raw = os.environ.get("A2A_AUTH_TOKENS")
    if raw:
        try:
            tokens = json.loads(raw)
        except ValueError:
            tokens = None
        # An empty object is an error, not a request to turn authentication off.
        if not isinstance(tokens, dict) or not tokens or not all(
            isinstance(subject, str) for subject in tokens.values()
        ):
            raise ValueError(
                "A2A_AUTH_TOKENS must be a non-empty JSON object of token->subject strings"
            )
        source = "A2A_AUTH_TOKENS"
    elif os.environ.get("A2A_API_KEY"):
        tokens, source = {os.environ["A2A_API_KEY"]: DEFAULT_PRODUCER_ID}, "A2A_API_KEY"
    else:
        return None
    # Never put the token into these messages.
    for token, subject in tokens.items():
        if not token or token != token.strip() or not token.isprintable():
            raise ValueError(
                f"{source}: a token must not be blank, start or end with spaces, "
                "or contain control characters"
            )
        if not subject:
            raise ValueError(f"{source}: a producer ID must not be empty")
    return tokens


def is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_loopback_host_header(value: str) -> bool:
    """Whether a Host header (name, optional port, bracketed IPv6) is loopback."""
    match = re.fullmatch(r"(?:\[([^\]]+)\]|([^:]+))(?::\d+)?", value.strip())
    return match is not None and is_loopback(match[1] or match[2])


class GatewayHTTPServer(ThreadingHTTPServer):
    """One thread per connection, for at most MAX_CONNECTIONS connections."""

    daemon_threads = True
    block_on_close = False  # server_close has its own time limit.
    request_queue_size = 128

    def __init__(self, *args, **kwargs):
        self._open = 0
        self._changed = threading.Condition()
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        with self._changed:
            full = self._open >= MAX_CONNECTIONS
            if not full:
                self._open += 1
        if full:
            logger.warning("Refused a connection: %d are open", MAX_CONNECTIONS)
            super().shutdown_request(request)
        else:
            super().process_request(request, client_address)

    def shutdown_request(self, request):
        super().shutdown_request(request)
        with self._changed:
            self._open -= 1
            self._changed.notify_all()

    def handle_error(self, request, client_address):
        # Mostly clients that left. The traceback holds no request content.
        logger.debug("HTTP connection failed", exc_info=True)

    # Called at the end of server_close.
    on_close = staticmethod(lambda: None)

    def server_close(self):
        """Stop listening, then let the requests in progress finish."""
        super().server_close()
        with self._changed:
            if not self._changed.wait_for(lambda: not self._open, DRAIN_TIMEOUT_S):
                logger.warning("Stopped with %d connections open", self._open)
        self.on_close()


class _HTTPServerV6(GatewayHTTPServer):
    address_family = socket.AF_INET6


def start_http_server(
    adapter: A2AToSW4RMAdapter,
    port: int = 8080,
    host: str = "127.0.0.1",
    auth_tokens: dict[str, str] | None = None,
) -> HTTPServer:
    """Start the A2A HTTP server in a background daemon thread.

    Binds to loopback by default. Without bearer tokens, a loopback bind
    accepts local requests as DEFAULT_PRODUCER_ID and any other bind is
    refused: the gateway must not be published unauthenticated.
    """
    if not is_loopback(host) and not auth_tokens:
        raise SystemExit(
            f"Refusing to bind A2A HTTP server to non-loopback address {host!r} "
            "without authentication. Set A2A_API_KEY (single token) or "
            "A2A_AUTH_TOKENS (JSON token->subject map) to publish externally."
        )
    handler_class = make_http_handler(
        adapter, auth_tokens=auth_tokens, allow_anonymous=not auth_tokens,
    )
    server_class = _HTTPServerV6 if ":" in host else GatewayHTTPServer
    try:
        server = server_class((host, port), handler_class)
    except (OSError, OverflowError) as error:
        raise SystemExit(
            f"Cannot listen on {host}:{port}: {error}. "
            "Choose another address with --http-port or --http-host."
        ) from None
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    if auth_tokens:
        logger.info("A2A HTTP server listening on http://%s:%d (bearer auth enabled)", host, port)
    else:
        logger.warning(
            "A2A HTTP server listening on http://%s:%d WITHOUT authentication "
            "(loopback bind only); set A2A_API_KEY before publishing externally",
            host, port,
        )
    return server


# --- Adapter Factory ---

class _Deadline(grpc.UnaryUnaryClientInterceptor):
    """No unary call waits longer than RPC_TIMEOUT_S; streams have no limit."""

    def intercept_unary_unary(self, continuation, details, request):
        timeout = min(details.timeout or RPC_TIMEOUT_S, RPC_TIMEOUT_S)
        return continuation(_CallDetails(
            details.method, timeout, details.metadata, details.credentials,
            details.wait_for_ready, details.compression,
        ), request)


class _CallDetails(NamedTuple("_CallDetails", [
    (name, object) for name in (
        "method", "timeout", "metadata", "credentials", "wait_for_ready", "compression")
]), grpc.ClientCallDetails):
    pass


def _connect(address: str) -> grpc.Channel:
    return channel_with_interceptors(address, _Deadline())


def create_adapter(
    registry_addr: str = "localhost:50052",
    router_addr: str = "localhost:50051",
    scheduler_addr: str = "localhost:50053",
    gateway_url: str = DEFAULT_GATEWAY_URL,
    **options,
) -> A2AToSW4RMAdapter:
    """Create an A2A adapter with SW4RM client connections."""
    return A2AToSW4RMAdapter(
        registry_client=RegistryClient(_connect(registry_addr)),
        router_client=RouterClient(_connect(router_addr)),
        scheduler_client=SchedulerClient(_connect(scheduler_addr)),
        gateway_url=gateway_url,
        **options,
    )


def local_url(host: str, port: int) -> str:
    """The URL that reaches a server bound to host from the same machine."""
    if host in ("", "0.0.0.0", "::"):
        host = "localhost"
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


def public_url(value: str) -> str:
    """Check a --public-url value."""
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise argparse.ArgumentTypeError(f"{value!r} is not an http(s) URL")
    return value


def seconds(value: str) -> float:
    """Check a timeout value."""
    try:
        number = float(value)
    except ValueError:
        number = 0.0
    if not 0 < number < float("inf"):
        raise argparse.ArgumentTypeError(f"{value!r} is not a positive number of seconds")
    return number


def serve(
    http_port: int = 8080,
    http_host: str = "127.0.0.1",
    registry_addr: str = "localhost:50052",
    router_addr: str = "localhost:50051",
    scheduler_addr: str = "localhost:50053",
    gateway_url: str | None = None,
    **options,
):
    """Start the A2A gateway.

    ``options`` go to A2AToSW4RMAdapter: ``ack_timeout``, ``task_timeout`` and
    ``task_store``.

    ``gateway_url`` is the address the Agent Card gives to clients. By default
    it is the bind address, which only works for clients on the same machine.
    """
    adapter = create_adapter(
        registry_addr=registry_addr,
        router_addr=router_addr,
        scheduler_addr=scheduler_addr,
        gateway_url=gateway_url or local_url(http_host, http_port),
        **options,
    )
    auth_tokens = load_auth_tokens()

    logger.info(
        "A2A Gateway adapter created. "
        "Connect SW4RM services at registry=%s router=%s scheduler=%s",
        registry_addr, router_addr, scheduler_addr,
    )

    # Agents send ACKs and replies to the producer of a message, so the gateway
    # listens as each producer it can be. The first request already needs this.
    producer_ids = sorted(set((auth_tokens or {"": DEFAULT_PRODUCER_ID}).values()))
    adapter.inbox = RouterInbox(_connect(router_addr), producer_ids, adapter.handle_envelope)
    # Start HTTP server for .well-known/agent.json and JSON-RPC
    http_server = start_http_server(
        adapter, http_port, host=http_host, auth_tokens=auth_tokens,
    )
    adapter.inbox.start()
    http_server.on_close = adapter.inbox.stop

    # Print agent card
    card = adapter.get_agent_card()
    logger.info("Agent Card: %s", json.dumps(card, indent=2))
    logger.info("A2A Gateway ready — HTTP port %d", http_port)

    return adapter, http_server


class _RemovedPort(argparse.Action):
    def __call__(self, parser, *args):
        parser.error(
            "--port was removed: the gRPC port 50054 of 0.6.0 is gone. "
            "Clients use HTTP; set its port with --http-port (default 8080)."
        )


@contextlib.contextmanager
def _catch_stop_signals() -> Iterator[socket.socket]:
    """Give a socket that has something to read once SIGINT or SIGTERM came.

    A Python handler that sets an Event or fills a queue is not enough: it only
    runs once the main thread is awake, and a signal just before the wait does
    not wake it. The system writes to this socket whenever the signal comes.
    """
    reader, writer = socket.socketpair()
    with reader, writer:
        writer.setblocking(False)
        signal.set_wakeup_fd(writer.fileno())
        try:
            for number in (signal.SIGINT, signal.SIGTERM):
                signal.signal(number, lambda signum, frame: None)
            yield reader
        finally:
            signal.set_wakeup_fd(-1)


def main():
    parser = argparse.ArgumentParser(description="A2A Gateway for SW4RM")
    parser.add_argument("--http-port", type=int, default=8080)
    parser.add_argument("--port", action=_RemovedPort, help=argparse.SUPPRESS)
    parser.add_argument(
        "--http-host",
        default=os.environ.get("A2A_HTTP_HOST", "127.0.0.1"),
        help="HTTP bind address (default 127.0.0.1; non-loopback requires A2A_API_KEY or A2A_AUTH_TOKENS)",
    )
    parser.add_argument(
        "--public-url",
        type=public_url,
        # argparse checks a string default too. An empty variable means unset.
        default=os.environ.get("A2A_PUBLIC_URL") or None,
        help="URL clients use to reach the gateway, for the Agent Card (default: the bind address)",
    )
    parser.add_argument("--registry", default=os.environ.get("REGISTRY_ADDR", "localhost:50052"))
    parser.add_argument("--router", default=os.environ.get("ROUTER_ADDR", "localhost:50051"))
    parser.add_argument("--scheduler", default=os.environ.get("SCHEDULER_ADDR", "localhost:50053"))
    parser.add_argument(
        "--ack-timeout", type=seconds, default=10.0,
        help="seconds until a task fails because its agent did not acknowledge the message (default 10)",
    )
    parser.add_argument(
        "--task-timeout", type=seconds, default=300.0,
        help="seconds until a task fails because its agent sent no final ACK (default 300)",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    )

    # Before the first request, so that an early signal also ends cleanly.
    with _catch_stop_signals() as stop:
        try:
            adapter, http_server = serve(
                http_port=args.http_port,
                http_host=args.http_host,
                registry_addr=args.registry,
                router_addr=args.router,
                scheduler_addr=args.scheduler,
                gateway_url=args.public_url,
                ack_timeout=args.ack_timeout,
                task_timeout=args.task_timeout,
            )
        except ValueError as error:  # A setting is wrong; a traceback would not help.
            raise SystemExit(f"Error: {error}") from None

        stop.recv(1)
        logger.info("Shutting down A2A gateway...")
        http_server.shutdown()
        http_server.server_close()


if __name__ == "__main__":
    main()
