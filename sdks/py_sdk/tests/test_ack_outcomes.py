"""What the ACK helpers report is what is known (spec 11, 11.1 and 11.2, acks.md)."""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import grpc
import pytest

from sw4rm import constants as C
from sw4rm.ack_integration import ACKLifecycleManager, MessageProcessor
from sw4rm.acks import ack_for_send_result, map_exception_to_error_code
from sw4rm.activity_buffer import ActivityBuffer, PersistentActivityBuffer, is_terminal_state
from sw4rm.envelope import build_envelope
from sw4rm.persistence import JSONFilePersistence


class Status(grpc.RpcError):
    def __init__(self, code):
        super().__init__(code.name)
        self._code = code

    def code(self):
        return self._code


def make(tmp_path, answer=None, **options):
    """An agent whose router answers with ``answer``, an exception or a reply."""
    sent = []

    def send_message(envelope):
        sent.append(envelope)
        if isinstance(answer, Exception):
            raise answer
        return answer or SimpleNamespace(accepted=True, reason="queued")

    buffer = PersistentActivityBuffer(
        persistence=JSONFilePersistence(str(tmp_path / "activity.json")), **options
    )
    manager = ACKLifecycleManager(SimpleNamespace(send_message=send_message), buffer, "me")
    return SimpleNamespace(
        sent=sent, buffer=buffer, manager=manager, processor=MessageProcessor(manager),
        acks=lambda: [json.loads(envelope["payload"]) for envelope in sent],
    )


def message(message_id="m1", **fields):
    return {"message_id": message_id, "message_type": C.DATA, "payload": b"{}", **fields}


def ack_for(message_id, stage, **fields):
    payload = {"ack_for_message_id": message_id, "ack_stage": stage, **fields}
    return {"message_id": "a", "message_type": C.ACKNOWLEDGEMENT, "payload": json.dumps(payload).encode()}


def saved(tmp_path):
    return PersistentActivityBuffer(persistence=JSONFilePersistence(str(tmp_path / "activity.json")))


def test_a_message_the_router_accepted_is_only_sent(tmp_path):
    agent = make(tmp_path)
    result = agent.manager.send_message_with_ack(message(state=C.SENT))
    assert (result.success, result.accepted) == (True, True)
    record = result.activity_record
    assert (record.envelope["state"], record.ack_stage) == (C.SENT, C.ACK_STAGE_UNSPECIFIED)
    assert [r.message_id for r in saved(tmp_path).reconcile()] == ["m1"]


def test_a_refused_message_is_rejected(tmp_path):
    agent = make(tmp_path, SimpleNamespace(accepted=False, reason="no"))
    record = agent.manager.send_message_with_ack(message()).activity_record
    assert (record.ack_stage, record.ack_note) == (C.REJECTED, "no")


@pytest.mark.parametrize("error, stage", [
    (Status(grpc.StatusCode.DEADLINE_EXCEEDED), C.ACK_STAGE_UNSPECIFIED),
    (Status(grpc.StatusCode.UNAVAILABLE), C.ACK_STAGE_UNSPECIFIED),
    (Status(grpc.StatusCode.INTERNAL), C.ACK_STAGE_UNSPECIFIED),
    (ConnectionResetError("reply lost"), C.ACK_STAGE_UNSPECIFIED),
    (Status(grpc.StatusCode.RESOURCE_EXHAUSTED), 5),
    (Status(grpc.StatusCode.UNAUTHENTICATED), 5),
    (TypeError("bad envelope"), 5),
])
def test_a_send_that_may_have_arrived_stays_open(tmp_path, error, stage):
    agent = make(tmp_path, error)
    result = agent.manager.send_message_with_ack(message())
    assert not result.success and not result.accepted
    record = saved(tmp_path).get("m1")
    assert (record.ack_stage, record.ack_note) == (stage, str(error))
    assert [r.message_id for r in saved(tmp_path).reconcile()] == ([] if stage else ["m1"])


@pytest.mark.skipif(os.name == "nt", reason="needs SIGKILL")
def test_a_kill_during_the_send_leaves_the_message_to_reconcile(tmp_path):
    child = """
import os, signal, sys
from types import SimpleNamespace
from sw4rm.ack_integration import ACKLifecycleManager
from sw4rm.activity_buffer import PersistentActivityBuffer
from sw4rm.persistence import JSONFilePersistence

def send(envelope):
    os.kill(os.getpid(), signal.SIGKILL)

buffer = PersistentActivityBuffer(persistence=JSONFilePersistence(sys.argv[1]))
ACKLifecycleManager(SimpleNamespace(send_message=send), buffer, "me").send_message_with_ack(
    {"message_id": "m1", "idempotency_token": "t", "payload": b"x"})
"""
    sdk = str(Path(__file__).resolve().parents[1])
    killed = subprocess.run(
        [sys.executable, "-c", child, str(tmp_path / "activity.json")],
        env={**os.environ, "PYTHONPATH": sdk}, capture_output=True, text=True, timeout=60,
    )
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    (record,) = saved(tmp_path).reconcile()
    assert (record.message_id, record.envelope["idempotency_token"]) == ("m1", "t")


def test_no_received_in_time_is_timed_out(tmp_path):
    agent = make(tmp_path)
    assert agent.manager.ack_timeout_seconds == 10
    for message_id in ("late", "received", "fresh"):
        agent.manager.send_message_with_ack(message(message_id))
    agent.manager.process_incoming_ack(ack_for("received", C.RECEIVED))
    for message_id in ("late", "received"):
        agent.buffer.get(message_id).ts_ms -= 11_000
    assert {r.message_id for r in agent.manager.reconcile_acks()} == {"late", "received"}
    record = saved(tmp_path).get("late")
    assert (record.ack_stage, record.error_code) == (C.TIMED_OUT, C.ACK_TIMEOUT)
    assert agent.buffer.get("received").ack_stage == C.RECEIVED
    assert agent.buffer.get("fresh").ack_stage == C.ACK_STAGE_UNSPECIFIED


def test_sending_goes_on_when_nobody_acknowledges(tmp_path):
    agent = make(tmp_path, max_items=3)
    for i in range(10):
        assert agent.manager.send_message_with_ack(message(f"m{i}")).success
        agent.buffer.get(f"m{i}").ts_ms -= 11_000


def test_what_a_full_buffer_timed_out_is_returned_once(tmp_path):
    agent = make(tmp_path, max_items=1)
    agent.manager.send_message_with_ack(message("lost"))
    agent.buffer.get("lost").ts_ms -= 11_000
    assert agent.manager.send_message_with_ack(message("next")).success
    assert [(r.message_id, r.ack_stage) for r in agent.manager.reconcile_acks()] == [
        ("lost", C.TIMED_OUT)
    ]
    assert agent.manager.reconcile_acks() == []


def test_a_message_that_times_out_during_the_check_is_returned(tmp_path, monkeypatch):
    agent = make(tmp_path)
    agent.manager.send_message_with_ack(message())
    sent = agent.buffer.get("m1").ts_ms
    ticks = iter([sent + 10_000])  # at the limit, and then just past it
    clock = SimpleNamespace(time=lambda: next(ticks, sent + 10_001) / 1000)
    monkeypatch.setattr("sw4rm.ack_integration.time", clock)
    found = agent.manager.reconcile_acks() + agent.manager.reconcile_acks()
    assert [r.message_id for r in found] == ["m1"]


@pytest.mark.parametrize("content_type", ["Application/JSON", "", "text/plain"])
def test_a_json_ack_is_read_whatever_its_content_type(tmp_path, content_type):
    agent = make(tmp_path)
    agent.manager.send_message_with_ack(message())
    ack = {**ack_for("m1", C.READ), "content_type": content_type}
    assert agent.manager.process_incoming_ack(ack).ack_stage == C.READ


def test_repeats_of_finished_work_at_the_same_time_get_its_outcome(tmp_path):
    agent = make(tmp_path)
    agent.processor.set_default_handler(lambda envelope: None)
    agent.processor.process_message(message(idempotency_token="t"))
    send, results = agent.manager.router.send_message, []

    def send_message(envelope):
        if not results:  # another repeat arrives while the first one is answered
            results.append(None)
            results.append(agent.processor.process_message(message("m3", idempotency_token="t")))
        return send(envelope)

    agent.manager.router.send_message = send_message
    assert agent.processor.process_message(message("m2", idempotency_token="t")).success
    assert results[1].success
    assert {a["ack_for_message_id"]: a["ack_stage"] for a in agent.acks()} == {
        "m1": F, "m2": F, "m3": F
    }


R, F = C.RECEIVED, C.FULFILLED


@pytest.mark.parametrize("stages, final", [
    ([F, C.READ], F), ([C.READ, R], C.READ), ([5, F], 5), ([C.TIMED_OUT, F], C.TIMED_OUT),
    ([C.REJECTED, C.REJECTED], C.REJECTED), ([F, F], F), ([F], F), ([R, 99], R), ([R, 0], R),
    ([7], 0), (["READ"], C.READ), ([10], 5),
])
@pytest.mark.parametrize("kind", ["memory", "persistent"])
def test_a_final_stage_never_changes(tmp_path, caplog, kind, stages, final):
    buffer = ActivityBuffer() if kind == "memory" else make(tmp_path).buffer
    buffer.record_outgoing(message())
    for stage in stages:
        buffer.ack({"ack_for_message_id": "m1", "ack_stage": stage, "error_code": 200})
    record = buffer.get("m1")
    assert record.ack_stage == final
    if len(stages) == 2 and stages[1] != 0:
        assert "Ignored an ACK for m1" in caplog.text


@pytest.mark.parametrize("stage, state", [(1, 2), (2, 3), (3, 4), (4, 5), (5, 6), (6, 7)])
def test_state_and_stage_agree(stage, state):
    acked, updated = ActivityBuffer(), ActivityBuffer()
    acked.record_outgoing(message(idempotency_token="t"))
    acked.ack({"ack_for_message_id": "m1", "ack_stage": stage})
    updated.record_outgoing(message(idempotency_token="t"))
    updated.update_state("m1", state)
    for buffer in (acked, updated):
        record = buffer.get_by_idempotency_token("t")
        assert (record.ack_stage, record.state) == (stage, state)
        assert is_terminal_state(record.state) == (buffer.unacked() == [])


def test_a_protobuf_ack_is_read(tmp_path):
    from sw4rm.protos import common_pb2

    agent = make(tmp_path)
    agent.manager.send_message_with_ack(message())
    payload = common_pb2.Ack(ack_for_message_id="m1", ack_stage=5, error_code=99, note="x")
    envelope = {"message_type": C.ACKNOWLEDGEMENT, "content_type": "application/protobuf",
                "payload": payload.SerializeToString()}
    assert agent.processor.process_message(envelope).success
    record = agent.buffer.get("m1")
    assert (record.ack_stage, record.error_code, record.ack_note) == (5, 99, "x")
    assert not agent.processor.process_message({**envelope, "payload": b"\xff\xff"}).success


def test_an_ack_for_a_received_message_changes_nothing(tmp_path):
    agent = make(tmp_path)
    agent.buffer.record_incoming(message("theirs"))
    assert agent.manager.process_incoming_ack(ack_for("theirs", F)) is None
    assert agent.manager.process_incoming_ack(ack_for("unknown", F)) is None
    assert agent.buffer.get("theirs").ack_stage == C.ACK_STAGE_UNSPECIFIED


def test_a_failing_handler_is_reported_as_failed(tmp_path):
    agent = make(tmp_path)
    agent.processor.set_default_handler(lambda envelope: 1 / 0)
    result = agent.processor.process_message(message())
    assert not result.success and "division by zero" in result.reason
    assert [ack["ack_stage"] for ack in agent.acks()] == [1, 2, 5]
    assert agent.buffer.get("m1").ack_stage == 5


def test_a_message_without_a_handler_is_not_a_success(tmp_path):
    agent = make(tmp_path)
    result = agent.processor.process_message(message(message_type=42))
    assert not result.success and "42" in result.reason
    last = agent.acks()[-1]
    assert (last["ack_stage"], last["error_code"]) == (C.REJECTED, C.UNSUPPORTED_MESSAGE_TYPE)


def test_a_repeated_operation_runs_once_even_after_a_restart(tmp_path):
    runs = []
    for attempt in range(3):
        agent = make(tmp_path)
        agent.processor.set_default_handler(lambda envelope: runs.append(envelope["message_id"]))
        for _ in range(2):  # the router may deliver the same attempt again
            assert agent.processor.process_message(
                message(f"m{attempt}", idempotency_token="t")
            ).success
        assert agent.acks()[-1]["ack_for_message_id"] == f"m{attempt}"
        assert agent.acks()[-1]["ack_stage"] == F
    assert runs == ["m0"]


def test_a_failed_operation_runs_again(tmp_path):
    agent = make(tmp_path)
    outcomes = [ValueError("first"), None]

    def handler(envelope):
        outcome = outcomes.pop(0)
        if outcome:
            raise outcome

    agent.processor.set_default_handler(handler)
    assert not agent.processor.process_message(message("m1", idempotency_token="t")).success
    assert agent.processor.process_message(message("m2", idempotency_token="t")).success


def test_work_that_a_crash_interrupted_runs_again(tmp_path):
    first = make(tmp_path)
    first.manager.auto_ack_received(message(idempotency_token="t"))
    first.buffer.flush()
    second = make(tmp_path)
    second.processor.set_default_handler(lambda envelope: None)
    assert second.processor.process_message(message(idempotency_token="t")).success


@pytest.mark.parametrize("message_id, answers", [("m1", 0), ("m2", 1)])
def test_a_repeat_during_the_work_does_not_start_it_twice(tmp_path, message_id, answers):
    agent = make(tmp_path)
    started, release, runs = threading.Event(), threading.Event(), []

    def handler(envelope):
        runs.append(envelope["message_id"])
        started.set()
        release.wait(60)

    agent.processor.set_default_handler(handler)
    worker = threading.Thread(
        target=agent.processor.process_message, args=(message(idempotency_token="t"),)
    )
    worker.start()
    try:
        assert started.wait(60)
        before = len(agent.sent)
        result = agent.processor.process_message(message(message_id, idempotency_token="t"))
        assert not result.success and "ALREADY_IN_PROGRESS" in result.reason
        refused = agent.acks()[before:]
        assert [a["error_code"] for a in refused] == [C.ALREADY_IN_PROGRESS] * answers
    finally:
        release.set()
        worker.join()
    assert runs == ["m1"]
    assert agent.buffer.get("m1").ack_stage == F


def test_an_expired_message_is_not_handled(tmp_path):
    agent, runs = make(tmp_path), []
    agent.processor.set_default_handler(lambda envelope: runs.append(envelope["message_id"]))
    old = {"seconds": int(time.time()) - 60, "nanos": 0}
    build = lambda **fields: {**build_envelope(producer_id="p", message_type=C.DATA), **fields}
    result = agent.processor.process_message(build(message_id="old", ttl_ms=100, timestamp=old))
    assert not result.success
    last = agent.acks()[-1]
    assert (last["ack_stage"], last["error_code"]) == (5, C.TTL_EXPIRED)
    agent.processor.process_message(build(message_id="no-limit", ttl_ms=0, timestamp=old))
    agent.processor.process_message(build(message_id="in-time", ttl_ms=120_000, timestamp=old))
    assert runs == ["no-limit", "in-time"]


def test_helper_does_not_call_acceptance_fulfilled():
    envelope = ack_for_send_result(producer_id="p", original_msg_id="m", accepted=True)
    assert json.loads(envelope["payload"])["ack_stage"] == C.ACK_STAGE_UNSPECIFIED


def test_the_deprecated_mapper_warns_at_the_caller():
    with pytest.warns(DeprecationWarning, match="DEFAULT_MAPPER") as caught:
        assert map_exception_to_error_code(ValueError()) == C.VALIDATION_ERROR
    assert caught[0].filename == __file__


def test_ack_stages_match_the_protocol():
    from sw4rm.activity_buffer import _ACK_STAGE_NAMES
    from sw4rm.protos import common_pb2

    assert _ACK_STAGE_NAMES == dict(common_pb2.AckStage.items())
