"""Calls that stay open must leave the reference servers able to answer others."""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

grpc = pytest.importorskip("grpc")

SERVICES_DIR = Path(__file__).resolve().parents[1] / "reference-services"
for path in (SERVICES_DIR, SERVICES_DIR / "hive"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import router_service  # noqa: E402
from coordination.server import CoordinationServer  # noqa: E402
from sw4rm.protos import (  # noqa: E402
    common_pb2,
    negotiation_room_pb2,
    negotiation_room_pb2_grpc,
    router_pb2,
    router_pb2_grpc,
)

EXHAUSTED = grpc.StatusCode.RESOURCE_EXHAUSTED


def _wait_until(condition) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.01)


@pytest.fixture
def start_router(tmp_path):
    cleanups = []

    def _start(**limits):
        service = router_service.RouterServiceImpl(db_path=str(tmp_path / "r.sqlite3"), **limits)
        server = router_service.build_server(service)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        cleanups.extend([service._sweeper_stop.set, lambda: server.stop(0).wait(), channel.close])
        return service, router_pb2_grpc.RouterServiceStub(channel)

    yield _start
    for cleanup in reversed(cleanups):
        cleanup()


@pytest.fixture
def start_room(tmp_path, monkeypatch):
    monkeypatch.setenv("SW4RM_NEGOTIATION_ROOM_DB", str(tmp_path / "n.sqlite3"))
    cleanups = []

    def _start(**limits):
        server = CoordinationServer(port=0, **limits)
        server.start()
        channel = grpc.insecure_channel(f"127.0.0.1:{server.port}")
        cleanups.extend([lambda: server.stop(0), channel.close])
        stub = negotiation_room_pb2_grpc.NegotiationRoomServiceStub(channel)
        stub.SubmitProposal(negotiation_room_pb2.SubmitProposalRequest(
            proposal=negotiation_room_pb2.NegotiationProposal(artifact_id="art", producer_id="p")
        ), timeout=5)
        return server.negotiation_room_service, stub

    yield _start
    for cleanup in reversed(cleanups):
        cleanup()


def _streams(stub, count: int) -> list:
    return [
        stub.StreamIncoming(router_pb2.StreamRequest(agent_id=f"agent-{n}")) for n in range(count)
    ]


def _open(service) -> int:
    with service.lock:
        return sum(map(len, service.active_streams.values()))


def test_many_connected_agents_do_not_block_an_ack(start_router) -> None:
    service, stub = start_router()
    streams = _streams(stub, 40)
    _wait_until(lambda: _open(service) == 40)

    message = common_pb2.Envelope(message_id="m", producer_id="p", message_type=common_pb2.DATA)
    assert stub.SendMessage(router_pb2.SendMessageRequest(msg=message), timeout=60).accepted
    seq = next(streams[0]).seq
    ack = stub.AckDelivery(router_pb2.DeliveryAckRequest(agent_id="agent-0", seq=seq), timeout=60)
    assert ack.recorded


def test_stream_above_the_limit_is_refused_and_a_freed_place_is_reused(start_router) -> None:
    service, stub = start_router(max_streams=2)
    streams = _streams(stub, 2)
    _wait_until(lambda: _open(service) == 2)

    late = router_pb2.StreamRequest(agent_id="late")
    with pytest.raises(grpc.RpcError) as refused:
        next(stub.StreamIncoming(late, timeout=5))
    assert refused.value.code() == EXHAUSTED
    # The refused agent is not registered, and other calls still work.
    assert "late" not in service.get_status()["active_agents"]
    stub.AckDelivery(router_pb2.DeliveryAckRequest(agent_id="agent-0", seq=1), timeout=5)

    streams[0].cancel()
    _wait_until(lambda: _open(service) == 1)
    accepted = stub.StreamIncoming(late)
    _wait_until(lambda: _open(service) == 2)
    accepted.cancel()


def _wait_calls(stub, count: int) -> list:
    request = negotiation_room_pb2.WaitForDecisionRequest(artifact_id="art", timeout_seconds=60)
    return [stub.WaitForDecision.future(request) for _ in range(count)]


def _waiting(room) -> int:
    with room._lock:
        return sum(map(len, room._waiters.values()))


def test_many_waiting_callers_do_not_block_a_vote_and_all_get_the_decision(start_room) -> None:
    room, stub = start_room()
    calls = _wait_calls(stub, 40)
    _wait_until(lambda: _waiting(room) == 40)

    vote = negotiation_room_pb2.NegotiationVote(artifact_id="art", critic_id="c", score=8)
    stub.SubmitVote(negotiation_room_pb2.SubmitVoteRequest(vote=vote), timeout=5)
    room.store_decision(negotiation_room_pb2.NegotiationDecision(
        artifact_id="art", outcome=negotiation_room_pb2.APPROVED
    ))
    outcomes = {call.result(timeout=10).decision.outcome for call in calls}
    assert outcomes == {negotiation_room_pb2.APPROVED}


def test_waiting_calls_are_limited_and_a_departed_caller_frees_its_place(start_room) -> None:
    room, stub = start_room(max_waiters=2)
    calls = _wait_calls(stub, 2)
    _wait_until(lambda: _waiting(room) == 2)
    assert _wait_calls(stub, 1)[0].exception(timeout=5).code() == EXHAUSTED

    calls[0].cancel()
    _wait_until(lambda: _waiting(room) == 1)
