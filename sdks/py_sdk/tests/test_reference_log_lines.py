"""What clients send cannot forge or flood the log of a reference service."""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import pytest

grpc = pytest.importorskip("grpc")

SERVICES_DIR = Path(__file__).resolve().parents[1] / "reference-services"
for folder in (SERVICES_DIR, SERVICES_DIR / "hive"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import router_service  # noqa: E402
import scheduler_service  # noqa: E402
from coordination.handoff_service import HandoffServiceImpl  # noqa: E402
from coordination.negotiation_room_service import NegotiationRoomServiceImpl  # noqa: E402
from coordination.workflow_service import WorkflowServiceImpl  # noqa: E402
from registry_service import RegistryServiceImpl  # noqa: E402
from sw4rm import logging as sw4rm_logging  # noqa: E402
from sw4rm.protos import (  # noqa: E402
    common_pb2,
    handoff_pb2,
    negotiation_room_pb2,
    registry_pb2,
    router_pb2,
    scheduler_pb2,
    workflow_pb2,
)

FORGED = "2026-01-01 00:00:00,000 [INFO] forged"
HOSTILE = f"x\n{FORGED}\r\n\x1b[2K\u2028" + "y" * 100_000


class _Context:
    """A call that nobody cancels, and that keeps the status it is given."""

    code = None

    def set_code(self, code):
        self.code = code

    def set_details(self, details):
        pass

    def is_active(self):
        return True

    def add_callback(self, callback):
        return True

    def send_initial_metadata(self, metadata):
        pass


def _call(method, request):
    context = _Context()
    response = method(request, context)
    assert context.code is None
    return response


def _handoff(tmp_path):
    service = HandoffServiceImpl()
    for name, answer in (("a", service.AcceptHandoff), ("r", service.RejectHandoff)):
        request_id = name + HOSTILE
        _call(service.RequestHandoff, handoff_pb2.HandoffRequest(
            request_id=request_id, from_agent=HOSTILE, to_agent=HOSTILE))
        _call(service.GetPendingHandoffs, handoff_pb2.GetPendingHandoffsRequest(agent_id=HOSTILE))
        _call(answer, handoff_pb2.HandoffResponse(
            request_id=request_id, accepting_agent=HOSTILE, rejection_reason=HOSTILE))
    assert _call(service.CompleteHandoff, handoff_pb2.CompleteHandoffRequest(
        request_id="a" + HOSTILE, status=handoff_pb2.COMPLETED)).success
    late = handoff_pb2.HandoffRequest(request_id=HOSTILE, from_agent="a", to_agent=HOSTILE)
    late.timeout.nanos = 1
    _call(service.RequestHandoff, late)
    assert service.get_handoff_status(HOSTILE) == handoff_pb2.EXPIRED
    return 9


def _negotiation_room(tmp_path):
    service = NegotiationRoomServiceImpl(db_path=str(tmp_path / "n.sqlite3"))
    _call(service.SubmitProposal, negotiation_room_pb2.SubmitProposalRequest(
        proposal=negotiation_room_pb2.NegotiationProposal(
            artifact_id=HOSTILE, producer_id=HOSTILE, negotiation_room_id=HOSTILE,
            artifact_type=negotiation_room_pb2.CODE, requested_critics=[HOSTILE])))
    _call(service.SubmitVote, negotiation_room_pb2.SubmitVoteRequest(
        vote=negotiation_room_pb2.NegotiationVote(
            artifact_id=HOSTILE, critic_id=HOSTILE, negotiation_room_id=HOSTILE,
            score=5, confidence=0.5, passed=True)))
    _call(service.GetVotes, negotiation_room_pb2.GetVotesRequest(artifact_id=HOSTILE))
    _call(service.GetDecision, negotiation_room_pb2.GetDecisionRequest(artifact_id=HOSTILE))
    return 4


def _workflow(tmp_path):
    service = WorkflowServiceImpl()
    definition = workflow_pb2.WorkflowDefinition(workflow_id=HOSTILE)
    definition.nodes[HOSTILE].node_id = HOSTILE
    definition.nodes[HOSTILE].agent_id = "a"
    _call(service.CreateWorkflow, workflow_pb2.CreateWorkflowRequest(definition=definition))
    _call(service.StartWorkflow, workflow_pb2.StartWorkflowRequest(workflow_id=HOSTILE))
    _call(service.GetWorkflowState, workflow_pb2.GetWorkflowStateRequest(workflow_id=HOSTILE))
    _call(service.ResumeWorkflow, workflow_pb2.ResumeWorkflowRequest(
        workflow_id=HOSTILE, node_id=HOSTILE))
    return 4


def _registry(tmp_path):
    service = RegistryServiceImpl(db_path=str(tmp_path / "g.sqlite3"))
    agent = registry_pb2.AgentDescriptor(agent_id=HOSTILE, name=HOSTILE)
    beat = registry_pb2.HeartbeatRequest(agent_id=HOSTILE)
    leave = registry_pb2.DeregisterAgentRequest(agent_id=HOSTILE, reason=HOSTILE)
    _call(service.Heartbeat, beat)
    _call(service.DeregisterAgent, leave)
    for _ in range(2):
        _call(service.RegisterAgent, registry_pb2.RegisterAgentRequest(agent=agent))
    _call(service.Heartbeat, beat)
    _call(service.DeregisterAgent, leave)
    return 7


def _router(tmp_path):
    service = router_service.RouterServiceImpl(db_path=str(tmp_path / "r.sqlite3"))
    try:
        message = common_pb2.Envelope(
            message_id=HOSTILE, producer_id=HOSTILE, message_type=common_pb2.DATA)
        send = router_pb2.SendMessageRequest(msg=message)
        assert not _call(service.SendMessage, send).accepted
        stream = service.StreamIncoming(router_pb2.StreamRequest(agent_id="b" + HOSTILE), _Context())
        service._ensure_agent_queue("b" + HOSTILE)
        assert _call(service.SendMessage, send).accepted
        seq = next(stream).seq
        for outcome in (
            router_pb2.DELIVERY_ACK_OUTCOME_DELIVERED,
            router_pb2.DELIVERY_ACK_OUTCOME_DELIVERED,
        ):
            _call(service.AckDelivery, router_pb2.DeliveryAckRequest(
                agent_id="b" + HOSTILE, seq=seq, message_id=HOSTILE, outcome=outcome))
        stream.close()
    finally:
        service._sweeper_stop.set()
        service._sweeper_thread.join()
    return 6


def _scheduler(tmp_path):
    service = scheduler_service.SchedulerServiceImpl(db_path=str(tmp_path / "s.sqlite3"))
    task = scheduler_pb2.SubmitTaskRequest(agent_id=HOSTILE, task_id=HOSTILE)
    preempt = scheduler_pb2.PreemptRequest(agent_id=HOSTILE, task_id=HOSTILE, reason=HOSTILE)
    _call(service.RequestPreemption, preempt)
    assert _call(service.SubmitTask, task).accepted
    assert not _call(service.SubmitTask, task).accepted
    _call(service.RequestPreemption, preempt)
    _call(service.ShutdownAgent, scheduler_pb2.ShutdownAgentRequest(agent_id=HOSTILE))
    _call(service.PollActivityBuffer, scheduler_pb2.PollActivityBufferRequest(agent_id=HOSTILE))
    _call(service.PurgeActivity, scheduler_pb2.PurgeActivityRequest(agent_id=HOSTILE))
    return 7


@pytest.mark.parametrize(
    "drive", [_handoff, _negotiation_room, _workflow, _registry, _router, _scheduler]
)
def test_client_text_stays_on_one_short_log_line(drive, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    expected = drive(tmp_path)
    messages = [record.getMessage() for record in caplog.records]
    assert sum(FORGED in message for message in messages) >= expected
    for message in messages:
        assert len(message.splitlines()) == 1 and "\x1b" not in message, message[:300]
        assert len(message) < 3000


def test_a_report_to_the_scheduler_stays_on_one_short_log_line(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(scheduler_service, "_transcript_append", lambda event: None)
    caplog.set_level(logging.DEBUG)
    agent = object.__new__(scheduler_service.SchedulerStreamHandler)
    agent.sessions = {}
    report = json.dumps({"stage": HOSTILE, "status": HOSTILE}).encode()
    agent._on_report(HOSTILE, report, HOSTILE)
    [message] = [record.getMessage() for record in caplog.records]
    assert FORGED in message and len(message.splitlines()) == 1 and len(message) < 3000


def test_a_correlation_id_cannot_start_a_line_in_the_plain_log():
    formatter = sw4rm_logging.StructuredFormatter(use_json=False)
    record = logging.LogRecord("n", logging.INFO, "f", 1, "hello", None, None)
    previous = sw4rm_logging.get_correlation_id()
    try:
        sw4rm_logging.set_correlation_id("a\n[2026-01-01] forged")
        assert len(formatter.format(record).splitlines()) == 1
        sw4rm_logging.set_correlation_id("0123456789")
        assert "[01234567...]" in formatter.format(record)
    finally:
        sw4rm_logging.set_correlation_id(previous)
