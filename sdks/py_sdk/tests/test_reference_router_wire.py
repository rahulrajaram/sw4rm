"""What producers and consumers see from the reference Router over real gRPC."""
from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

grpc = pytest.importorskip("grpc")

HIVE_DIR = Path(__file__).resolve().parents[1] / "reference-services" / "hive"
if str(HIVE_DIR) not in sys.path:
    sys.path.insert(0, str(HIVE_DIR))

import router_service  # noqa: E402
import state_store  # noqa: E402
from registry_service import RegistryServiceImpl  # noqa: E402
from sw4rm.protos import common_pb2, registry_pb2, router_pb2, router_pb2_grpc  # noqa: E402
from sw4rm.runtime.agent import Agent  # noqa: E402

DEADLINE = 20


@pytest.fixture
def start_router(tmp_path):
    cleanups = []

    def _start(**limits):
        service = router_service.RouterServiceImpl(db_path=str(tmp_path / "r.sqlite3"), **limits)
        server = router_service.build_server(service)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")

        def stop():
            channel.close()
            server.stop(0).wait()
            service._sweeper_stop.set()
            service._sweeper_thread.join()

        cleanups.append(stop)
        return service, router_pb2_grpc.RouterServiceStub(channel)

    yield _start
    for cleanup in cleanups:
        cleanup()


def _open(stub, agent_id):
    """A stream that the router has registered."""
    stream = stub.StreamIncoming(router_pb2.StreamRequest(agent_id=agent_id), timeout=DEADLINE)
    stream.initial_metadata()
    return stream


def _envelope(message_id, producer="a", kind=common_pb2.DATA, **fields):
    fields = {"content_type": "application/json", "correlation_id": "c-1", **fields}
    return common_pb2.Envelope(
        message_id=message_id, producer_id=producer, message_type=kind, **fields
    )


def _send(stub, envelope):
    return stub.SendMessage(router_pb2.SendMessageRequest(msg=envelope), timeout=DEADLINE)


def _ack(message_id, ack_id="ack", producer="b", **fields):
    fields = {"payload": json.dumps({"ack_for_message_id": message_id, "ack_stage": 1}).encode(), **fields}
    return _envelope(ack_id, producer, common_pb2.ACKNOWLEDGEMENT, **fields)


def _queued(service, agent_id):
    return service.get_status()["queue_sizes"].get(agent_id, 0)


def test_the_stream_answers_before_there_is_any_message(start_router):
    _, stub = start_router()
    _open(stub, "b")  # initial_metadata() raises on the deadline
    assert _send(stub, _envelope("m-1")).accepted


@pytest.mark.parametrize("fields", [
    {},
    {"payload": b'{"ack_for_message_id": "m-1", "ack_stage": "FULFILLED"}'},
    {
        "content_type": "application/protobuf",
        "payload": common_pb2.Ack(
            ack_for_message_id="m-1", ack_stage=common_pb2.FULFILLED
        ).SerializeToString(),
    },
], ids=["number", "name", "protobuf"])
def test_an_ack_reaches_the_producer_and_nobody_else(start_router, fields):
    _, stub = start_router()
    a, b, other = (_open(stub, agent) for agent in ("a", "b", "other"))
    _send(stub, _envelope("m-1"))

    ack = _ack("m-1", **fields)
    assert _send(stub, ack).accepted
    received = next(a).msg
    assert (received.message_id, received.payload) == ("ack", ack.payload)
    # An ACK in the queue of the others would arrive between the two messages.
    _send(stub, _envelope("m-2"))
    for stream in (b, other):
        assert [next(stream).msg.message_id for _ in range(2)] == ["m-1", "m-2"]


def test_an_ack_survives_a_router_restart(start_router):
    _, stub = start_router()
    for agent in ("a", "b"):
        _open(stub, agent).cancel()
    _send(stub, _envelope("m-1"))
    _, restarted = start_router()  # same database
    assert _send(restarted, _ack("m-1")).accepted
    assert next(_open(restarted, "a")).msg.message_id == "ack"


def test_an_ack_that_cannot_be_delivered_is_refused_with_the_reason(start_router):
    _, stub = start_router()
    _open(stub, "a")
    _open(stub, "b")
    _send(stub, _envelope("m-1"))
    _send(stub, _envelope("m-2", producer="never-streamed"))
    _send(stub, _ack("m-1", ack_id="ack-1"))
    for envelope, reason in (
        (_ack("unknown"), "NO_ROUTE"),
        (_ack("m-2"), "NO_ROUTE"),
        (_ack("ack-1", producer="a"), "itself an ACK"),
        (_ack("", payload=b"not json"), "ack_for_message_id"),
        (_ack("", payload=b"[1]"), "ack_for_message_id"),
        (_ack("", content_type="application/protobuf", payload=b"\xff"), "ack_for_message_id"),
    ):
        response = _send(stub, envelope)
        assert not response.accepted
        assert reason in response.reason


def test_the_reason_counts_queued_and_skipped_recipients(start_router):
    service, stub = start_router(max_queue_size=1)
    nobody = _send(stub, _envelope("m-0"))
    assert not nobody.accepted and nobody.reason.startswith("NO_ROUTE")

    _open(stub, "b").cancel()
    assert _send(stub, _envelope("m-1")).reason == "Message queued for 1 recipients"
    _open(stub, "a").cancel()
    service._ensure_agent_queue("c")
    # b may already have taken m-1 before its stream ended, so fill it for sure.
    _send(stub, _envelope("m-2"))
    full = _send(stub, _envelope("m-3"))
    assert not full.accepted and full.reason.startswith("BUFFER_FULL")

    service._ensure_agent_queue("d")
    partial = _send(stub, _envelope("m-4"))
    assert partial.accepted
    assert partial.reason == (
        "Message queued for 1 recipients; skipped 2 recipients with full queues"
    )
    assert _queued(service, "d") == 1


def test_a_message_too_large_to_deliver_is_refused_and_later_ones_arrive(start_router):
    _, stub = start_router()
    stream = _open(stub, "b")
    limit = router_service._MAX_ITEM_BYTES
    rest = router_pb2.StreamItem(
        msg=_envelope("m-1", payload=b"x" * limit), seq=2**63 - 1
    ).ByteSize() - limit

    # The request itself fits; only the item for the consumer would be too large.
    refused = _send(stub, _envelope("m-1", payload=b"x" * (limit - rest + 1)))
    assert not refused.accepted
    assert refused.reason == f"OVERSIZE_PAYLOAD: the message is over {limit} bytes"

    assert _send(stub, _envelope("m-2", payload=b"x" * (limit - rest))).accepted
    assert _send(stub, _envelope("m-3")).accepted
    assert [next(stream).msg.message_id for _ in range(2)] == ["m-2", "m-3"]


def test_an_oversized_message_from_an_older_version_does_not_block_the_others(
    start_router, monkeypatch, caplog
):
    _, stub = start_router()
    _open(stub, "b").cancel()
    limit = router_service._MAX_ITEM_BYTES
    monkeypatch.setattr(router_service, "_MAX_ITEM_BYTES", 2 * limit)
    request = router_pb2.SendMessageRequest(msg=_envelope("m-1", payload=b"x" * limit))
    request.msg.payload = b"x" * (2 * limit - request.ByteSize())
    assert _send(stub, request.msg).accepted
    monkeypatch.undo()

    assert _send(stub, _envelope("m-2")).accepted
    assert next(_open(stub, "b")).msg.message_id == "m-2"
    assert "Discarding oversized message" in caplog.text


def test_an_empty_agent_id_is_refused(start_router, tmp_path):
    _, stub = start_router()
    _open(stub, "b")
    with pytest.raises(grpc.RpcError) as error:
        next(stub.StreamIncoming(router_pb2.StreamRequest(), timeout=DEADLINE))
    assert error.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert not _send(stub, _envelope("m-1", producer="")).accepted
    registry = RegistryServiceImpl(db_path=str(tmp_path / "g.sqlite3"))
    response = registry.RegisterAgent(registry_pb2.RegisterAgentRequest(), None)
    assert not response.accepted and "agent_id" in response.reason


def test_a_message_that_nobody_received_in_time_is_reported_to_its_producer(start_router):
    service, stub = start_router()
    a = _open(stub, "a")
    service._ensure_agent_queue("offline")
    service._ensure_agent_queue("offline-too")
    _send(stub, _envelope("m-1", ttl_ms=1))
    notice = next(a).msg  # the deadline fails the test if there is none
    assert notice.message_type == common_pb2.ACKNOWLEDGEMENT
    assert notice.correlation_id == "c-1"
    assert json.loads(notice.payload) == {
        "ack_for_message_id": "m-1",
        "ack_stage": common_pb2.FAILED,
        "error_code": common_pb2.TTL_EXPIRED,
        "note": "ttl_expired",
    }
    assert _queued(service, "offline") == _queued(service, "offline-too") == 0


def _store(tmp_path, **kwargs):
    store = state_store.RouterStateStore(str(tmp_path / "s.sqlite3"), **kwargs)
    for agent in ("a", "b", "c"):
        store.ensure_agent(agent)
    return store


def _expire(store, now):
    dropped, notified = store.expire_messages(router_service._expiry_notice, 10, now=now)
    return [copy.agent_id for copy in dropped], notified


def test_no_failure_is_reported_if_some_consumer_received_the_message(tmp_path):
    store = _store(tmp_path)
    store.accept_message(_envelope("m-1", ttl_ms=1000), 0, ["b", "c"], 10, now=100)
    assert store.claim_next("b", now=100.5)
    assert _expire(store, 100.9) == ([], [])
    assert _expire(store, 101) == (["c"], [])


def test_every_expired_message_is_reported_when_the_log_is_full(tmp_path, monkeypatch):
    monkeypatch.setattr(state_store, "_LOG_PRUNE_INTERVAL", 1)
    store = _store(tmp_path, log_limit=1)
    for n in range(3):
        store.accept_message(_envelope(f"m-{n}", ttl_ms=1000), 0, ["b"], 10, now=100)
    assert _expire(store, 101) == (["b"] * 3, ["a"] * 3)


def test_an_expired_message_is_not_delivered_even_before_the_sweep(tmp_path):
    store = _store(tmp_path)
    store.accept_message(_envelope("m-1", ttl_ms=1000), 0, ["b"], 10, now=100)
    store.accept_message(_envelope("m-2"), 0, ["b"], 10, now=100)
    _seq, blob = store.claim_next("b", now=10**9)
    assert common_pb2.Envelope.FromString(blob).message_id == "m-2"
    assert _expire(store, 101) == (["b"], ["a"])


def test_the_log_is_bounded_but_keeps_messages_that_are_still_queued(tmp_path, monkeypatch):
    monkeypatch.setattr(state_store, "_LOG_PRUNE_INTERVAL", 2)
    store = _store(tmp_path, log_limit=4)
    store.accept_message(_envelope("queued", payload=b"secret"), 6, ["b"], 10)
    for n in range(11):
        store.accept_message(_envelope(f"m-{n}"), 0, [], 10)
    assert store.count_logged() == 4 + 1
    assert store.find_message("m-0") is None
    assert store.find_message("queued").producer_id == "a"
    assert all(b"secret" not in entry["envelope_blob"] for entry in store.load_message_log())


def test_the_database_is_private_to_its_user(tmp_path):
    store = _store(tmp_path)
    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600


@pytest.mark.parametrize("to, preempted", [
    ({}, ["a", "b"]), ({"to": "a"}, ["a"]), ({"to": "nobody"}, []), ({"to": None}, ["a", "b"]),
])
def test_everybody_gets_a_control_message_and_only_the_named_agent_obeys(
    start_router, to, preempted
):
    _, stub = start_router()
    agents = [Agent(name, name) for name in ("a", "b")]
    streams = [_open(stub, agent.agent_id) for agent in agents]
    payload = json.dumps({"type": "PREEMPT_REQUEST", "reason": "urgent", **to}).encode()
    _send(stub, _envelope("c-1", "scheduler", common_pb2.CONTROL, payload=payload))
    for agent, stream in zip(agents, streams):
        message = next(stream).msg
        assert message.payload == payload
        agent.on_control({"content_type": message.content_type, "payload": message.payload})
    assert [agent.agent_id for agent in agents if agent.safe_point()] == preempted
