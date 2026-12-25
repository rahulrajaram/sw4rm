"""Consumer-ACK delivery contract tests for the reference Router.

Covers the S2 family of the campaign's crash-conformance invariants:
- S2a: a message accepted by the router survives a process restart and is
  delivered after restart (no lost accepted messages).
- S2b: a consumer that receives a stream item but dies before processing
  gets the message REDELIVERED (the historical yield-time-deletion bug).
- AckDelivery releases the pending row exactly once.
- Lease expiry redelivers unacked rows.
"""

from __future__ import annotations

import sqlite3
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

pytest.importorskip("grpc")

sys.path.insert(0, str(Path(__file__).parent.parent / "reference-services" / "hive"))

from sw4rm.protos import router_pb2  # noqa: E402
from reference_config import load_reference_service_config  # noqa: E402
from state_store import RouterStateStore  # noqa: E402


def _db_path(tmp_path: Path) -> str:
    return str(tmp_path / "router.sqlite3")


def _make_envelope(message_id: str):
    from sw4rm.protos import common_pb2

    return common_pb2.Envelope(
        producer_id="producer-1",
        message_type=common_pb2.MessageType.DATA,
        content_type="application/json",
        payload=b'{"hello": "world"}',
        message_id=message_id,
    )


def _make_router(tmp_path: Path, monkeypatch=None):
    
    from router_service import RouterServiceImpl

    router = RouterServiceImpl(db_path=_db_path(tmp_path))
    # Deterministic tests: disable the background sweeper; drive
    # _sweep_expired_leases manually.
    router._sweeper_stop.set()
    return router


def _rows(tmp_path: Path) -> list[tuple[int, str]]:
    """(seq, status) of every message the database still holds."""
    with closing(sqlite3.connect(_db_path(tmp_path))) as con:
        return con.execute(
            "SELECT seq, status FROM router_pending_messages ORDER BY seq"
        ).fetchall()


def _send(router, *message_ids: str) -> None:
    for message_id in message_ids:
        router.SendMessage(
            router_pb2.SendMessageRequest(msg=_make_envelope(message_id)), None
        )


def _ids(items) -> list[str]:
    return [item.msg.message_id for item in items]


def _register_consumer(router, agent_id: str):
    router._ensure_agent_queue(agent_id)


class _FakeStreamContext:
    def is_active(self):
        return True

    def add_callback(self, callback):
        return True

    def send_initial_metadata(self, metadata):
        pass


def _drain_stream(router, agent_id: str, count: int = 1, timeout: float = 3.0):
    """Pull up to `count` items from StreamIncoming without acking."""
    import threading

    items = []

    def _run():
        for item in router.StreamIncoming(
            router_pb2.StreamRequest(agent_id=agent_id), _FakeStreamContext()
        ):
            items.append(item)
            if len(items) >= count:
                break

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    thread.join(timeout)
    return items


def test_ack_delivery_releases_row_exactly_once(tmp_path: Path) -> None:
    """Ack removes the pending row; a second ack reports not-recorded."""
    router = _make_router(tmp_path)
    _register_consumer(router, "consumer-1")
    # producer excluded from targets; register a producer queue too so it has a target
    _register_consumer(router, "producer-1")
    resp = router.SendMessage(
        router_pb2.SendMessageRequest(msg=_make_envelope("m-1")),
        None,
    )
    assert resp.accepted

    items = _drain_stream(router, "consumer-1", count=1)
    assert len(items) == 1
    seq = items[0].seq
    assert seq > 0

    ack = router.AckDelivery(
        router_pb2.DeliveryAckRequest(agent_id="consumer-1", seq=seq), None
    )
    assert ack.recorded is True

    # Second ack for the same seq: unknown row -> not recorded.
    ack2 = router.AckDelivery(
        router_pb2.DeliveryAckRequest(agent_id="consumer-1", seq=seq), None
    )
    assert ack2.recorded is False

    # The row is gone from the store: restart replays nothing for it.
    assert _rows(tmp_path) == []


def test_s2b_unacked_stream_item_is_redelivered_on_reconnect(tmp_path: Path) -> None:
    """The historical loss: receive-but-not-ack then reconnect => redelivery."""
    router = _make_router(tmp_path)
    _register_consumer(router, "consumer-1")
    _register_consumer(router, "producer-1")
    resp = router.SendMessage(
        router_pb2.SendMessageRequest(msg=_make_envelope("m-loss")), None
    )
    assert resp.accepted

    items = _drain_stream(router, "consumer-1", count=1)
    assert len(items) == 1, "first delivery should arrive"
    first_seq = items[0].seq

    # Consumer dies WITHOUT acking; a new stream starts (reconnect).
    redelivered = _drain_stream(router, "consumer-1", count=1)
    assert len(redelivered) == 1, "unacked message must be redelivered on reconnect"
    assert redelivered[0].seq == first_seq

    # This time the consumer acks; the message must NOT come back again.
    router.AckDelivery(
        router_pb2.DeliveryAckRequest(agent_id="consumer-1", seq=first_seq), None
    )
    nothing = _drain_stream(router, "consumer-1", count=1, timeout=1.5)
    assert nothing == [], "acked message must not be redelivered"


def test_lease_expiry_redelivers_unacked_rows(tmp_path: Path) -> None:
    """The lease sweeper resets stale in-flight rows for redelivery."""
    router = _make_router(tmp_path)
    _register_consumer(router, "consumer-1")
    _register_consumer(router, "producer-1")
    resp = router.SendMessage(
        router_pb2.SendMessageRequest(msg=_make_envelope("m-lease")), None
    )
    assert resp.accepted

    items = _drain_stream(router, "consumer-1", count=1)
    assert len(items) == 1
    seq = items[0].seq

    # No ack. Lease is 30s by default; shrink it and sweep.
    router.delivery_lease_seconds = 0.05
    import time as _t

    _t.sleep(0.1)
    redelivered = router._sweep_expired_leases()
    assert redelivered >= 1

    # Sweeper re-enqueued; a stream delivers it again.
    again = _drain_stream(router, "consumer-1", count=1)
    assert len(again) == 1 and again[0].seq == seq


@pytest.mark.parametrize("agent_id,outcome", [("other-agent", 0), ("", 0), ("consumer-1", 999)])
def test_ack_cannot_release_another_recipient_or_invalid_outcome(tmp_path, agent_id, outcome):
    router = _make_router(tmp_path)
    _register_consumer(router, "consumer-1")
    router.SendMessage(router_pb2.SendMessageRequest(msg=_make_envelope("owned")), None)
    item = _drain_stream(router, "consumer-1")[0]
    response = router.AckDelivery(router_pb2.DeliveryAckRequest(
        agent_id=agent_id, seq=item.seq, outcome=outcome), None)
    assert not response.recorded
    assert _rows(tmp_path) == [(item.seq, "in_flight")]


def test_expired_ack_cannot_delete_a_pending_redelivery(tmp_path):
    router = _make_router(tmp_path)
    _register_consumer(router, "consumer-1")
    router.SendMessage(router_pb2.SendMessageRequest(msg=_make_envelope("expired")), None)
    item = _drain_stream(router, "consumer-1")[0]
    router._state_store.expire_in_flight(0, now=time.time() + 1)
    response = router.AckDelivery(router_pb2.DeliveryAckRequest(
        agent_id="consumer-1", seq=item.seq), None)
    assert not response.recorded
    assert _rows(tmp_path) == [(item.seq, "pending")]


def test_s2a_accepted_message_survives_restart(tmp_path: Path) -> None:
    """A message accepted before a kill is delivered after restart."""
    from sw4rm.protos import router_pb2

    router = _make_router(tmp_path)
    _register_consumer(router, "consumer-1")
    _register_consumer(router, "producer-1")
    resp = router.SendMessage(
        router_pb2.SendMessageRequest(msg=_make_envelope("m-restart")), None
    )
    assert resp.accepted
    del router  # simulate process death

    router2 = _make_router(tmp_path)
    items = _drain_stream(router2, "consumer-1", count=1)
    assert len(items) == 1
    assert items[0].msg.message_id == "m-restart"
    # Ack releases it across the restart too.
    ack = router2.AckDelivery(
        router_pb2.DeliveryAckRequest(agent_id="consumer-1", seq=items[0].seq), None
    )
    assert ack.recorded
    assert _rows(tmp_path) == []


def test_unacked_message_is_redelivered_after_restart(tmp_path: Path) -> None:
    router = _make_router(tmp_path)
    _register_consumer(router, "consumer-1")
    _send(router, "m-1")
    assert _ids(_drain_stream(router, "consumer-1")) == ["m-1"]

    assert _ids(_drain_stream(_make_router(tmp_path), "consumer-1")) == ["m-1"]


def test_opening_a_second_store_leaves_a_live_router_alone(tmp_path: Path) -> None:
    router = _make_router(tmp_path)
    _register_consumer(router, "consumer-1")
    _send(router, "m-1")
    item = _drain_stream(router, "consumer-1")[0]

    RouterStateStore(_db_path(tmp_path))

    assert router.AckDelivery(
        router_pb2.DeliveryAckRequest(agent_id="consumer-1", seq=item.seq), None
    ).recorded


def _fill_queue_behind_an_unacked_message(router) -> None:
    router.max_queue_size = 2
    _register_consumer(router, "consumer-1")
    _send(router, "m-1", "m-2")
    assert _ids(_drain_stream(router, "consumer-1")) == ["m-1"]
    _send(router, "m-3")


def test_reconnect_redelivers_in_order_when_the_queue_is_full(tmp_path: Path) -> None:
    router = _make_router(tmp_path)
    _fill_queue_behind_an_unacked_message(router)
    assert _ids(_drain_stream(router, "consumer-1", count=3)) == ["m-1", "m-2", "m-3"]


def test_lease_expiry_redelivers_in_order_when_the_queue_is_full(tmp_path: Path) -> None:
    router = _make_router(tmp_path)
    _fill_queue_behind_an_unacked_message(router)
    router.delivery_lease_seconds = -1
    assert router._sweep_expired_leases() == 1
    assert _ids(_drain_stream(router, "consumer-1", count=3)) == ["m-1", "m-2", "m-3"]


def test_restart_keeps_accepted_messages_above_a_smaller_limit(tmp_path: Path, monkeypatch) -> None:
    router = _make_router(tmp_path)
    _register_consumer(router, "consumer-1")
    _send(router, "m-1", "m-2", "m-3")

    monkeypatch.setenv("REFERENCE_ROUTER_MAX_QUEUE_SIZE", "1")
    restarted = _make_router(tmp_path)
    assert restarted.max_queue_size == 1
    assert _ids(_drain_stream(restarted, "consumer-1", count=3)) == ["m-1", "m-2", "m-3"]


def test_new_message_above_the_limit_is_refused(tmp_path: Path) -> None:
    router = _make_router(tmp_path)
    router.max_queue_size = 1
    _register_consumer(router, "consumer-1")
    _send(router, "m-1")
    refused = router.SendMessage(
        router_pb2.SendMessageRequest(msg=_make_envelope("m-2")), None
    )
    assert not refused.accepted
    assert _ids(_drain_stream(router, "consumer-1", count=2, timeout=1.0)) == ["m-1"]


def test_consumer_that_left_while_waiting_does_not_take_the_message(tmp_path: Path) -> None:
    class LeavesWhileWaiting(_FakeStreamContext):
        checks = 0

        def is_active(self):
            self.checks += 1
            return self.checks == 1

    router = _make_router(tmp_path)
    _register_consumer(router, "consumer-1")
    _send(router, "m-1")
    request = router_pb2.StreamRequest(agent_id="consumer-1")
    assert list(router.StreamIncoming(request, LeavesWhileWaiting())) == []
    assert [status for _, status in _rows(tmp_path)] == ["pending"]
    assert _ids(_drain_stream(router, "consumer-1")) == ["m-1"]


def test_a_waiting_stream_gets_a_new_message(tmp_path: Path) -> None:
    router = _make_router(tmp_path)
    _register_consumer(router, "consumer-1")
    timer = threading.Timer(0.3, _send, (router, "m-late"))
    timer.start()
    assert _ids(_drain_stream(router, "consumer-1")) == ["m-late"]
    timer.join()


def test_unreadable_row_is_dropped_and_the_next_one_delivered(tmp_path: Path) -> None:
    router = _make_router(tmp_path)
    _register_consumer(router, "consumer-1")
    _send(router, "m-bad", "m-good")
    with closing(sqlite3.connect(_db_path(tmp_path))) as con:
        con.execute("UPDATE router_pending_messages SET message_blob = X'FF' WHERE message_id = 'm-bad'")
        con.commit()
    assert _ids(_drain_stream(router, "consumer-1")) == ["m-good"]
    assert len(_rows(tmp_path)) == 1


def test_racing_claims_acks_and_expiry_lose_nothing(tmp_path: Path) -> None:
    """Every message is acked by someone, however claims and sweeps interleave."""
    router = _make_router(tmp_path)
    store = router._state_store
    _register_consumer(router, "consumer-1")
    expected = [f"m-{n}" for n in range(30)]
    _send(router, *expected)
    acked: list[int] = []
    deadline = time.monotonic() + 30

    def consume():
        while _rows(tmp_path) and time.monotonic() < deadline:
            claimed = store.claim_next("consumer-1")
            if claimed and store.ack_delivery(claimed[0], "consumer-1"):
                acked.append(claimed[0])

    def disturb():
        while _rows(tmp_path) and time.monotonic() < deadline:
            store.expire_in_flight(-1)
            store.reset_in_flight("consumer-1")

    threads = [threading.Thread(target=target) for target in (consume, consume, disturb)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert _rows(tmp_path) == []
    assert len(acked) == len(set(acked)) == len(expected)


def test_explicit_queue_limit_beats_the_configuration(tmp_path: Path, monkeypatch) -> None:
    from router_service import RouterServiceImpl

    monkeypatch.setenv("REFERENCE_ROUTER_MAX_QUEUE_SIZE", "5")
    router = RouterServiceImpl(db_path=_db_path(tmp_path), max_queue_size=2)
    router._sweeper_stop.set()
    assert router.max_queue_size == 2
    router._apply_runtime_config(load_reference_service_config("router"))
    assert router.max_queue_size == 2
    assert _make_router(tmp_path).max_queue_size == 5


def test_recent_messages_are_the_newest_in_order_after_restart(tmp_path: Path) -> None:
    router = _make_router(tmp_path)
    _register_consumer(router, "consumer-1")
    _send(router, "m-1", "m-2", "m-3")
    restarted = _make_router(tmp_path)
    assert [m["message_id"] for m in restarted.get_recent_messages(2)] == ["m-2", "m-3"]
    _send(restarted, "m-4")
    assert [m["message_id"] for m in restarted.get_recent_messages(2)] == ["m-3", "m-4"]
