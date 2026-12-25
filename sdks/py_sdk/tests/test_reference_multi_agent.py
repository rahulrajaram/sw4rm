"""The multi-agent example acknowledges every delivery and keeps its stream open."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

grpc = pytest.importorskip("grpc")

SERVICES_DIR = Path(__file__).resolve().parents[1] / "reference-services"
if str(SERVICES_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICES_DIR))

import sw4rm_multi_agent as demo  # noqa: E402
from sw4rm.protos import router_pb2  # noqa: E402

DELIVERED = router_pb2.DELIVERY_ACK_OUTCOME_DELIVERED
PERMANENT_FAILURE = router_pb2.DELIVERY_ACK_OUTCOME_PERMANENT_FAILURE
SHUTDOWN = {"command": "shutdown"}


def _unavailable() -> Exception:
    return grpc.aio.AioRpcError(
        grpc.StatusCode.UNAVAILABLE, grpc.aio.Metadata(), grpc.aio.Metadata()
    )


class FakeStub:
    """Serves one list of (seq, payload) per opened stream."""

    def __init__(self, streams, ack_errors=0) -> None:
        self.streams = list(streams)
        self.ack_errors = ack_errors
        self.acks: list[tuple[int, int]] = []

    async def StreamIncoming(self, request):
        for seq, payload in self.streams.pop(0):
            if isinstance(payload, Exception):
                raise payload
            body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            item = router_pb2.StreamItem(seq=seq)
            item.msg.message_id = f"m-{seq}"
            item.msg.payload = body
            yield item

    async def AckDelivery(self, request):
        if self.ack_errors:
            self.ack_errors -= 1
            raise _unavailable()
        self.acks.append((request.seq, request.outcome))
        return router_pb2.DeliveryAckResponse(recorded=True)


class Agent(demo.SW4RMAgent):
    async def handle_message(self, envelope: dict) -> None:
        self.seen.append(envelope["payload"])
        if envelope["payload"] == {"type": "bad"}:
            raise ValueError("cannot handle this")


@pytest.fixture
def run_agent(monkeypatch):
    monkeypatch.setattr(demo, "RECONNECT_SECONDS", 0)

    def _run(stub):
        async def main():
            router = demo.AsyncRouterClient.__new__(demo.AsyncRouterClient)
            router._stub = stub
            router.logger = demo.get_logger("test")
            agent = Agent(
                "a", "A", [], router, *[None] * 7
            )
            agent.seen = []
            agent.running = True
            await asyncio.wait_for(agent._message_loop(), timeout=10)
            return agent

        return asyncio.run(main())

    return _run


def test_failed_message_is_released_and_the_loop_continues(run_agent) -> None:
    stub = FakeStub([[(1, {"type": "bad"}), (2, {"type": "good"}), (3, SHUTDOWN)]])
    agent = run_agent(stub)
    assert agent.seen == [{"type": "bad"}, {"type": "good"}]
    assert stub.acks == [(1, PERMANENT_FAILURE), (2, DELIVERED), (3, DELIVERED)]
    assert agent.running is False


def test_failed_ack_does_not_end_the_loop_or_repeat_the_work(run_agent) -> None:
    good = {"type": "good"}
    stub = FakeStub([[(1, good), (2, good), (1, good), (3, SHUTDOWN)]], ack_errors=1)
    agent = run_agent(stub)
    assert len(agent.seen) == 2
    assert [seq for seq, _ in stub.acks] == [2, 1, 3]


def test_stream_is_reopened_when_it_breaks(run_agent) -> None:
    stub = FakeStub([[(1, _unavailable())], [], [(2, {"type": "good"}), (3, SHUTDOWN)]])
    assert run_agent(stub).seen == [{"type": "good"}]


def test_messages_for_others_and_binary_payloads_are_acknowledged(run_agent) -> None:
    stub = FakeStub([[(1, {"_target": "b"}), (2, b"\xff"), (3, SHUTDOWN)]])
    agent = run_agent(stub)
    assert agent.seen == ["\ufffd"]
    assert stub.acks == [(1, DELIVERED), (2, DELIVERED), (3, DELIVERED)]
