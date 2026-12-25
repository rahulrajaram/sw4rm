"""A producer learns the outcome of its message over a real router."""
from __future__ import annotations

import sys
from pathlib import Path

import grpc
import pytest

from sw4rm import constants as C
from sw4rm.ack_integration import ACKLifecycleManager, MessageProcessor
from sw4rm.activity_buffer import PersistentActivityBuffer
from sw4rm.clients import RouterClient
from sw4rm.envelope import build_envelope
from sw4rm.persistence import JSONFilePersistence
from sw4rm.protos import common_pb2

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "reference-services" / "hive"))

import router_service  # noqa: E402


@pytest.fixture
def router(tmp_path):
    service = router_service.RouterServiceImpl(db_path=str(tmp_path / "r.sqlite3"))
    server = router_service.build_server(service)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
        yield RouterClient(channel)
    server.stop(0).wait()
    service._sweeper_stop.set()
    service._sweeper_thread.join()


class Agent:
    def __init__(self, name, router, path):
        self.name, self.router = name, router
        self.buffer = PersistentActivityBuffer(persistence=JSONFilePersistence(str(path / name)))
        self.manager = ACKLifecycleManager(router, self.buffer, name)
        self.processor = MessageProcessor(self.manager)
        self.stream = router.stream_incoming(name)
        self.stream.initial_metadata()

    def receive(self):
        item = next(self.stream)
        result = self.processor.process_message({
            field.name: getattr(item.msg, field.name) for field in item.msg.DESCRIPTOR.fields
        })
        self.router.ack_delivery(self.name, item.seq, item.msg.message_id)
        return result


@pytest.mark.parametrize("fails", [False, True])
def test_the_producer_learns_the_outcome(router, tmp_path, fails):
    producer, consumer = Agent("a", router, tmp_path), Agent("b", router, tmp_path)

    def handler(envelope):
        assert envelope["payload"] == b"work"
        if fails:
            raise ValueError("cannot do it")

    consumer.processor.set_default_handler(handler)
    envelope = build_envelope(producer_id="a", message_type=C.DATA, payload=b"work", ttl_ms=60_000)
    sent = producer.manager.send_message_with_ack(envelope)
    assert sent.accepted and sent.activity_record.ack_stage == C.ACK_STAGE_UNSPECIFIED

    assert consumer.receive().success is not fails
    stages = []
    for _ in range(3):
        producer.receive()
        stages.append(sent.activity_record.ack_stage)
    assert stages == [C.RECEIVED, C.READ, common_pb2.AckStage.Value("FAILED") if fails else C.FULFILLED]
    assert producer.buffer.unacked() == []
    if fails:
        assert "cannot do it" in sent.activity_record.ack_note


def test_a_message_that_reaches_nobody_is_not_accepted(router, tmp_path):
    producer = Agent("a", router, tmp_path)
    result = producer.manager.send_message_with_ack(build_envelope(producer_id="a", message_type=C.DATA, payload=b"x"))
    assert not result.accepted and result.reason.startswith("NO_ROUTE")
    assert result.activity_record.ack_stage == C.REJECTED
