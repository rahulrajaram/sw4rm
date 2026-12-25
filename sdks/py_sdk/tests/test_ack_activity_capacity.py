"""A full activity log must never stop message handling or acknowledgement."""

import json
from types import SimpleNamespace

import pytest

from sw4rm import constants as C
from sw4rm.ack_integration import ACKLifecycleManager, MessageProcessor
from sw4rm.activity_buffer import ActivityBuffer, PersistentActivityBuffer
from sw4rm.exceptions import BufferFullError
from sw4rm.persistence import JSONFilePersistence


class FakeRouter:
    def __init__(self, mode="accept"):
        self.mode = mode
        self.sent = []

    def send_message(self, envelope):
        self.sent.append(envelope)
        if self.mode == "raise":
            raise ConnectionError("router down")
        return SimpleNamespace(accepted=self.mode == "accept", reason=self.mode)


def message(message_id, message_type=C.DATA):
    return {"message_id": message_id, "message_type": message_type, "payload": b"{}"}


def make(tmp_path, max_items, mode="accept"):
    router = FakeRouter(mode)
    buffer = PersistentActivityBuffer(
        max_items=max_items, persistence=JSONFilePersistence(tmp_path / "activity.json")
    )
    manager = ACKLifecycleManager(router, buffer, "agent-1")
    processor = MessageProcessor(manager)
    handled = []

    def handler(envelope):
        handled.append(envelope["message_id"])

    processor.set_default_handler(handler)
    return SimpleNamespace(
        router=router, buffer=buffer, manager=manager, processor=processor, handled=handled
    )


@pytest.mark.parametrize("mode", ["accept", "refuse", "raise"])
def test_agent_keeps_handling_and_tracking_past_capacity(tmp_path, mode):
    agent = make(tmp_path, max_items=8, mode=mode)
    ids = [f"m{i}" for i in range(30)]
    for message_id in ids:
        agent.processor.process_message(message(message_id))

    assert agent.handled == ids
    assert len(agent.router.sent) == 3 * len(ids)  # RECEIVED, READ, FULFILLED
    assert agent.buffer.get("m29").ack_stage == C.FULFILLED
    assert agent.manager.get_pending_acks() == []


def test_refused_final_ack_is_recorded_on_the_message(tmp_path):
    agent = make(tmp_path, max_items=8, mode="refuse")
    agent.processor.process_message(message("m1"))
    reloaded = PersistentActivityBuffer(
        persistence=JSONFilePersistence(tmp_path / "activity.json")
    )
    record = reloaded.get("m1")
    assert record.ack_stage == C.FULFILLED
    assert "ACK not accepted: refuse" in record.ack_note


def test_log_full_of_unfinished_messages_does_not_block_new_ones(tmp_path):
    agent = make(tmp_path, max_items=2)
    agent.buffer.record_incoming(message("stuck-1"))
    agent.buffer.record_incoming(message("stuck-2"))

    result = agent.processor.process_message(message("new"))

    assert result.accepted
    assert agent.handled == ["new"]
    assert len(agent.router.sent) == 3
    assert [r.message_id for r in agent.buffer.unacked()] == ["stuck-1", "stuck-2"]


def test_ordinary_send_is_still_rejected_when_only_unfinished_remain(tmp_path):
    agent = make(tmp_path, max_items=1)
    agent.buffer.record_incoming(message("stuck"))
    result = agent.manager.send_message_with_ack(message("out"))
    assert not result.success
    assert agent.router.sent == []


def test_processed_ack_messages_do_not_stay_pending(tmp_path):
    agent = make(tmp_path, max_items=8)
    ack = message("ack-1", C.ACKNOWLEDGEMENT)
    ack["payload"] = b'{"ack_for_message_id": "unknown", "ack_stage": 3}'
    agent.processor.process_message(ack)
    assert agent.manager.get_pending_acks() == []


@pytest.mark.parametrize("kind", ["memory", "persistent"])
def test_eviction_is_opt_in_and_keeps_unfinished(tmp_path, kind):
    def build(name, **options):
        if kind == "memory":
            return ActivityBuffer(max_items=2, **options)
        store = JSONFilePersistence(tmp_path / f"{name}.json")
        return PersistentActivityBuffer(max_items=2, persistence=store, **options)

    for name, options in (("default", {}), ("evicting", {"evict_finished": True})):
        buffer = build(name, **options)
        buffer.record_incoming(message("a"))
        buffer.record_incoming({**message("b"), "idempotency_token": "token-b"})
        buffer.ack({"ack_for_message_id": "b", "ack_stage": C.FULFILLED})
        if not options:
            with pytest.raises(BufferFullError):
                buffer.record_incoming(message("c"))
            continue
        buffer.record_incoming(message("c"))
        assert [r.message_id for r in buffer.recent()] == ["a", "c"]
        assert buffer.get_by_idempotency_token("token-b") is None
        with pytest.raises(BufferFullError):
            buffer.record_incoming(message("d"))


def test_loading_into_a_smaller_evicting_buffer_keeps_unfinished(tmp_path):
    path = tmp_path / "activity.json"
    buffer = PersistentActivityBuffer(persistence=JSONFilePersistence(path))
    for message_id in "abcd":
        buffer.record_incoming(message(message_id))
    buffer.ack({"ack_for_message_id": "c", "ack_stage": C.FULFILLED})
    buffer.flush()

    smaller = PersistentActivityBuffer(
        max_items=2, persistence=JSONFilePersistence(path), evict_finished=True
    )
    assert [r.message_id for r in smaller.recent()] == ["a", "b", "d"]


def test_two_agents_do_not_acknowledge_acks_forever(tmp_path):
    """With a router that forwards ACK envelopes, traffic must die out."""
    in_flight = []

    def agent(name, peer):
        (tmp_path / name).mkdir()
        built = make(tmp_path / name, max_items=100)
        built.router.send_message = lambda envelope: (
            in_flight.append((peer, envelope)) or SimpleNamespace(accepted=True, reason="")
        )
        return built

    agents = {"a": agent("a", "b"), "b": agent("b", "a")}
    agents["a"].manager.send_message_with_ack(message("m1"))
    delivered = 0
    while in_flight and delivered < 50:
        target, envelope = in_flight.pop(0)
        agents[target].processor.process_message(envelope)
        delivered += 1

    assert delivered == 4  # the message, then RECEIVED, READ and FULFILLED
    assert agents["b"].handled == ["m1"]
    assert agents["a"].buffer.get("m1").ack_stage == C.FULFILLED


@pytest.mark.parametrize("payload", [b"not json", b"\xff", b"[]", b'{"ack_stage": "x"}'])
def test_malformed_ack_is_not_answered(tmp_path, payload):
    agent = make(tmp_path, max_items=8)
    agent.processor.process_message({**message("bad", C.ACKNOWLEDGEMENT), "payload": payload})
    assert agent.router.sent == []


@pytest.mark.parametrize("payload", [
    b"not json", b"\xff", b"[]", b"{}", b'{"ack_for_message_id": "m1", "ack_stage": "x"}', None,
])
def test_malformed_ack_is_reported_as_a_failure(tmp_path, payload):
    agent = make(tmp_path, max_items=8)
    agent.buffer.record_outgoing(message("m1"))
    ack = {**message("bad", C.ACKNOWLEDGEMENT), "payload": payload}
    result = agent.processor.process_message(ack)
    assert not result.success and not result.accepted
    assert agent.buffer.get("m1").ack_stage == C.ACK_STAGE_UNSPECIFIED
    with pytest.raises(ValueError):
        agent.manager.process_incoming_ack(ack)


def test_a_failed_save_does_not_change_what_the_router_answered(tmp_path, monkeypatch):
    agent = make(tmp_path, max_items=8)
    agent.buffer.record_incoming(message("m1"))

    def full_disk():
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(agent.buffer, "flush", full_disk)
        with pytest.raises(OSError, match="disk full"):
            agent.manager.auto_ack_fulfilled("m1", "done")
    agent.buffer.flush()
    saved = PersistentActivityBuffer(persistence=JSONFilePersistence(tmp_path / "activity.json"))
    assert (saved.get("m1").ack_stage, saved.get("m1").ack_note) == (C.FULFILLED, "done")
    assert saved.get(agent.router.sent[0]["message_id"]).ack_stage == C.FULFILLED


def test_a_failed_save_does_not_send_failed_after_fulfilled(tmp_path, monkeypatch):
    agent = make(tmp_path, max_items=8)
    real = agent.buffer.flush

    def flush():
        if agent.handled:
            raise OSError("disk full")
        real()

    monkeypatch.setattr(agent.buffer, "flush", flush)
    with pytest.raises(OSError, match="disk full"):
        agent.processor.process_message(message("m1"))
    stages = [json.loads(sent["payload"])["ack_stage"] for sent in agent.router.sent]
    assert stages == [C.RECEIVED, C.READ, C.FULFILLED]


@pytest.mark.parametrize("mode", ["accept", "refuse", "raise"])
def test_our_own_acks_do_not_fill_the_buffer_without_auto_ack(tmp_path, mode):
    agent = make(tmp_path, max_items=8, mode=mode)
    agent.manager.auto_ack = False
    for i in range(30):
        agent.processor.process_message(message(f"m{i}"))
    assert agent.buffer.unacked() == []
    assert agent.buffer.get("m29").ack_stage == C.FULFILLED


def test_without_auto_ack_a_sent_message_waits_for_its_ack(tmp_path):
    agent = make(tmp_path, max_items=8)
    agent.manager.auto_ack = False
    agent.manager.send_message_with_ack(message("out"))
    assert [r.message_id for r in agent.manager.get_unacked_outgoing()] == ["out"]
