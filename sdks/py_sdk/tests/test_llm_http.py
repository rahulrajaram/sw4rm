"""The paid LLM clients against real HTTP servers on loopback."""

import asyncio
import json
import logging
import os
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from sw4rm.llm import factory
from sw4rm.llm.client import (
    LLMAuthenticationError,
    LLMContextLengthError,
    LLMError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from sw4rm.llm.rate_limiter import reset_global_rate_limiter

KEY = "sk-test-not-a-real-key"
PROMPT = "a private prompt"


class Server:
    """Answers every POST with ``reply(handler)`` and records what it was sent."""

    def __init__(self, reply):
        self.requests = requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                requests.append((dict(self.headers), body))
                try:
                    reply(self)
                except OSError:
                    pass  # The client gave up first.

            do_GET = do_POST

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.01,), daemon=True)
        self._thread.start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


def answer(status, body, content_type="application/json", headers=()):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()

    def reply(handler):
        handler.send_response(status)
        handler.send_header("content-type", content_type)
        handler.send_header("content-length", str(len(data)))
        for name, value in headers:
            handler.send_header(name, value)
        handler.end_headers()
        handler.wfile.write(data)

    return reply


def events(*items):
    lines = []
    for item in items:
        if isinstance(item, dict) and "type" in item:
            lines.append(f"event: {item['type']}\n")
        lines.append(f"data: {item if isinstance(item, str) else json.dumps(item)}\n\n")
    return answer(200, "".join(lines).encode(), "text/event-stream")


@pytest.fixture
def serve():
    servers = []

    def start(reply):
        servers.append(Server(reply))
        return servers[-1]

    yield start
    for server in servers:
        server.close()


@pytest.fixture(params=["anthropic", "groq"])
def provider(request, monkeypatch):
    pytest.importorskip(request.param)
    return request.param


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in ("ANTHROPIC", "GROQ"):
        for suffix in ("API_KEY", "DEFAULT_MODEL", "BASE_URL"):
            monkeypatch.delenv(f"{name}_{suffix}", raising=False)
    for name in [name for name in os.environ if name.startswith("LLM_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    reset_global_rate_limiter()
    yield
    reset_global_rate_limiter()


@pytest.fixture
def client_for(monkeypatch):
    def make(provider, server, **kwargs):
        monkeypatch.setenv(f"{provider.upper()}_BASE_URL", server.url)
        return factory.create_llm_client(client_type=provider, api_key=KEY, **kwargs)

    return make


async def ask(client, streaming, **kwargs):
    if streaming:
        return "".join([part async for part in client.stream_query(PROMPT, **kwargs)])
    return (await client.query(PROMPT, **kwargs)).content


def anthropic_message(content, stop_reason="end_turn"):
    return {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-6",
        "content": content, "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": 3, "output_tokens": 5},
    }


def groq_message(text, finish_reason="stop"):
    return {
        "id": "c1", "object": "chat.completion", "created": 1, "model": "openai/gpt-oss-120b",
        "choices": [{
            "index": 0, "finish_reason": finish_reason, "logprobs": None,
            "message": {"role": "assistant", "content": text},
        }],
        "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8},
    }


def anthropic_events(text, stop_reason="end_turn", complete=True):
    start = {"type": "message_start", "message": anthropic_message([], None)}
    thinking = {"type": "content_block_delta", "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "secret thoughts"}}
    delta = {"type": "content_block_delta", "index": 1,
             "delta": {"type": "text_delta", "text": text}}
    end = [
        {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None},
         "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    return events(start, thinking, *([delta] if text else []), *(end if complete else []))


def groq_events(text, finish_reason="stop", complete=True):
    def chunk(delta, reason=None):
        return {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "m",
                "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}

    return events(chunk({"role": "assistant", "content": text}),
                  *([chunk({}, finish_reason), "[DONE]"] if complete else []))


def good_reply(provider, streaming, text="hello"):
    if provider == "anthropic":
        if streaming:
            return anthropic_events(text)
        return answer(200, anthropic_message([
            {"type": "thinking", "thinking": "secret thoughts", "signature": "x"},
            {"type": "text", "text": text},
        ]))
    return groq_events(text) if streaming else answer(200, groq_message(text))


both_ways = pytest.mark.parametrize("streaming", [False, True], ids=["query", "stream"])


@both_ways
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.asyncio
async def test_redirect_to_another_host_gets_neither_key_nor_prompt(
    provider, streaming, status, serve, client_for
):
    other = serve(good_reply(provider, streaming))
    first = serve(answer(status, b"", headers=[("location", other.url + "/v1/messages")]))

    with pytest.raises(LLMError, match="redirect"):
        await ask(client_for(provider, first), streaming)

    assert len(first.requests) == 1
    assert other.requests == []


@both_ways
@pytest.mark.asyncio
async def test_default_request_and_answer(provider, streaming, serve, client_for):
    server = serve(good_reply(provider, streaming))

    assert await ask(client_for(provider, server), streaming) == "hello"

    body = json.loads(server.requests[0][1])
    assert "temperature" not in body
    assert body["max_tokens"] == 16000
    assert body["model"] == {
        "anthropic": "claude-sonnet-5-6", "groq": "openai/gpt-oss-120b"
    }[provider]


@both_ways
@pytest.mark.asyncio
async def test_temperature_is_sent_when_set(provider, streaming, serve, client_for):
    server = serve(good_reply(provider, streaming))
    await ask(client_for(provider, server), streaming, temperature=0.25)
    assert json.loads(server.requests[0][1])["temperature"] == 0.25


@both_ways
@pytest.mark.parametrize("status,message,expected", [
    (401, "bad key", LLMAuthenticationError),
    (403, "forbidden", LLMAuthenticationError),
    (429, "slow down", LLMRateLimitError),
    (400, "prompt is too long: 9 tokens > 8 maximum", LLMContextLengthError),
    (413, "too large", LLMContextLengthError),
    (400, "other", LLMError),
])
@pytest.mark.asyncio
async def test_errors_are_typed_and_hide_the_key(
    provider, streaming, status, message, expected, serve, client_for
):
    server = serve(answer(
        status,
        {"error": {"type": "x", "message": f"{message} ({KEY})"}},
        headers=[("x-should-retry", "false")],
    ))
    with pytest.raises(LLMError) as caught:
        await ask(client_for(provider, server), streaming)
    assert type(caught.value) is expected
    assert KEY not in "".join(traceback.format_exception(None, caught.value, caught.value.__traceback__))


@pytest.mark.asyncio
async def test_a_harmless_cause_is_kept(provider, serve, client_for):
    server = serve(answer(400, {"error": {"type": "x", "message": "other"}}))
    with pytest.raises(LLMError) as caught:
        await ask(client_for(provider, server), False)
    assert caught.value.__cause__.status_code == 400


@both_ways
@pytest.mark.asyncio
async def test_timeout_covers_the_retries(provider, streaming, serve, client_for):
    release = threading.Event()
    server = serve(lambda handler: release.wait(30))
    client = client_for(provider, server, timeout=1.5)
    started = time.monotonic()
    try:
        with pytest.raises(LLMTimeoutError):
            await ask(client, streaming)
    finally:
        release.set()
    # Each of the three attempts may take 1.5 s if they do not share the timeout.
    assert client._client.timeout is None  # Two that end together can cancel each other.
    assert time.monotonic() - started < 4.4


@both_ways
@pytest.mark.parametrize("reason", ["max_tokens", "refusal"])
@pytest.mark.asyncio
async def test_answer_without_text_is_an_error(provider, streaming, reason, serve, client_for):
    if provider == "groq":
        if reason == "refusal":
            pytest.skip("Groq has no such stop reason")
        reply = groq_events("", "length") if streaming else answer(200, groq_message("", "length"))
    elif streaming:
        reply = anthropic_events("", reason)
    else:
        reply = answer(200, anthropic_message([], reason))
    with pytest.raises(LLMError, match="stop reason"):
        await ask(client_for(provider, serve(reply)), streaming)


@pytest.mark.asyncio
async def test_cut_stream_is_an_error(provider, serve, client_for):
    make = anthropic_events if provider == "anthropic" else groq_events
    client = client_for(provider, serve(make("half an ans", complete=False)))
    parts = []
    with pytest.raises(LLMError, match="before the answer was complete"):
        async for part in client.stream_query(PROMPT):
            parts.append(part)
    assert parts == ["half an ans"]


@pytest.mark.asyncio
async def test_prompt_above_the_budget_is_refused_at_once(provider, serve, client_for, monkeypatch):
    monkeypatch.setenv("LLM_RATE_LIMIT_TOKENS_PER_MIN", "1000")
    server = serve(good_reply(provider, False))
    with pytest.raises(LLMRateLimitError, match="whole budget"):
        await asyncio.wait_for(client_for(provider, server).query("x" * 100_000), 10)
    assert server.requests == []


def test_client_never_shows_the_key(provider, serve, client_for):
    client = client_for(provider, serve(good_reply(provider, False)))
    assert KEY not in f"{client!r} {client}"


@pytest.mark.asyncio
async def test_short_model_name(serve, client_for):
    pytest.importorskip("anthropic")
    server = serve(good_reply("anthropic", False))
    await client_for("anthropic", server, model="sonnet").query(PROMPT)
    assert json.loads(server.requests[0][1])["model"] == "claude-sonnet-5-6"


def test_unchosen_provider_warns_once(monkeypatch, caplog):
    monkeypatch.setattr(factory, "_warned_about_mock", False)
    with caplog.at_level(logging.WARNING):
        factory.create_llm_client(client_type="mock")
        assert caplog.records == []
        factory.create_llm_client()
        factory.create_llm_client()
    assert [r.getMessage() for r in caplog.records if "canned" in r.getMessage()] == [
        "No LLM provider chosen: using the mock client, which returns canned text. "
        "Set LLM_CLIENT_TYPE or pass client_type."
    ]
