"""What agents see from the coordination server over real gRPC."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

grpc = pytest.importorskip("grpc")
from google.protobuf import duration_pb2  # noqa: E402

SERVICES_DIR = Path(__file__).resolve().parents[1] / "reference-services"
if str(SERVICES_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICES_DIR))

from coordination import handoff_service  # noqa: E402
from coordination.server import CoordinationServer  # noqa: E402
from sw4rm.protos import (  # noqa: E402
    handoff_pb2,
    handoff_pb2_grpc,
    negotiation_room_pb2,
    negotiation_room_pb2_grpc,
    workflow_pb2,
    workflow_pb2_grpc,
)

Code = grpc.StatusCode


@pytest.fixture
def channel(tmp_path, monkeypatch):
    monkeypatch.setenv("SW4RM_NEGOTIATION_ROOM_DB", str(tmp_path / "n.sqlite3"))
    server = CoordinationServer(port=0)
    server.start()
    with grpc.insecure_channel(f"127.0.0.1:{server.port}") as open_channel:
        yield open_channel
    server._server.stop(0).wait()


def _code(call, request):
    """The status code of a call."""
    try:
        call(request, timeout=20)
    except grpc.RpcError as error:
        return error.code()
    return Code.OK


@pytest.fixture
def handoffs(channel):
    return handoff_pb2_grpc.HandoffServiceStub(channel)


def _request(stub, request_id="h-1", **fields):
    return _code(stub.RequestHandoff, handoff_pb2.HandoffRequest(
        request_id=request_id, from_agent="a", to_agent="b", **fields))


def _answer(call, agent, request_id="h-1"):
    return _code(call, handoff_pb2.HandoffResponse(request_id=request_id, accepting_agent=agent))


def _pending(stub):
    response = stub.GetPendingHandoffs(
        handoff_pb2.GetPendingHandoffsRequest(agent_id="b"), timeout=20)
    return [request.request_id for request in response.pending_requests]


def _complete(stub, status=handoff_pb2.COMPLETED):
    return stub.CompleteHandoff(
        handoff_pb2.CompleteHandoffRequest(request_id="h-1", status=status), timeout=20
    ).success


def test_only_the_target_accepts_or_rejects_a_handoff(handoffs):
    assert _request(handoffs) == Code.OK
    assert _answer(handoffs.AcceptHandoff, "stranger") == Code.PERMISSION_DENIED
    assert _answer(handoffs.AcceptHandoff, "") == Code.PERMISSION_DENIED
    assert _answer(handoffs.RejectHandoff, "stranger") == Code.PERMISSION_DENIED
    assert _pending(handoffs) == ["h-1"]
    assert _answer(handoffs.AcceptHandoff, "b") == Code.OK
    assert _answer(handoffs.AcceptHandoff, "b") == Code.FAILED_PRECONDITION


def test_a_handoff_is_completed_once_and_only_after_acceptance(handoffs):
    _request(handoffs)
    assert not _complete(handoffs)
    assert not _complete(handoffs, handoff_pb2.ACCEPTED)
    assert _pending(handoffs) == ["h-1"]
    _answer(handoffs.AcceptHandoff, "b")
    assert not _complete(handoffs, handoff_pb2.PENDING)
    assert not _complete(handoffs, handoff_pb2.EXPIRED)
    assert _complete(handoffs)
    assert not _complete(handoffs)


def test_a_rejected_handoff_cannot_be_completed(handoffs):
    _request(handoffs)
    assert _answer(handoffs.RejectHandoff, "") == Code.OK  # the field is optional here
    assert not _complete(handoffs)


def test_a_handoff_expires_after_its_timeout_and_not_without_one(handoffs):
    _request(handoffs, timeout=duration_pb2.Duration(nanos=1000))
    _request(handoffs, "h-2")
    assert _pending(handoffs) == ["h-2"]
    assert _answer(handoffs.AcceptHandoff, "b") == Code.FAILED_PRECONDITION
    assert not _complete(handoffs)


@pytest.mark.parametrize("fields", [{}, {"timeout": duration_pb2.Duration(nanos=1000)}])
def test_marking_a_handoff_as_expired_succeeds_when_it_is_expired_already(handoffs, fields):
    _request(handoffs, **fields)
    assert _complete(handoffs, handoff_pb2.EXPIRED)
    assert _complete(handoffs, handoff_pb2.EXPIRED)
    assert not _complete(handoffs)
    assert _pending(handoffs) == []


def test_an_accepted_handoff_does_not_expire(monkeypatch):
    service = handoff_service.HandoffServiceImpl()
    clock = [0.0]
    monkeypatch.setattr(handoff_service.time, "monotonic", lambda: clock[0])
    service.RequestHandoff(handoff_pb2.HandoffRequest(
        request_id="h", from_agent="a", to_agent="b", timeout=duration_pb2.Duration(seconds=5)), None)
    service.AcceptHandoff(handoff_pb2.HandoffResponse(request_id="h", accepting_agent="b"), None)
    clock[0] = 100.0
    assert service.get_handoff_status("h") == handoff_pb2.ACCEPTED


def test_large_contexts_never_make_the_pending_list_unreadable(handoffs):
    part = b"x" * (1536 * 1024)
    for n in range(4):
        assert _request(handoffs, f"h-{n}", context_snapshot=part) == Code.OK
    assert _request(handoffs, "big", context_snapshot=b"x" * (5 << 20)) == Code.INVALID_ARGUMENT
    seen = []
    while pending := _pending(handoffs):
        assert _answer(handoffs.AcceptHandoff, "b", pending[0]) == Code.OK
        seen.append(pending[0])
    assert seen == ["h-0", "h-1", "h-2", "h-3"]


@pytest.fixture
def workflows(channel):
    return workflow_pb2_grpc.WorkflowServiceStub(channel)


def _create(stub, dependencies, workflow_id="w"):
    definition = workflow_pb2.WorkflowDefinition(workflow_id=workflow_id)
    for node_id, names in dependencies.items():
        definition.nodes[node_id].node_id = node_id
        definition.nodes[node_id].dependencies.extend(names)
    return stub.CreateWorkflow(
        workflow_pb2.CreateWorkflowRequest(definition=definition), timeout=20)


def _statuses(state):
    return {node_id: node.status for node_id, node in state.node_states.items()}


def test_a_workflow_starts_and_runs_to_its_end_as_nodes_are_reported(workflows):
    assert _create(workflows, {"a": [], "b": ["a"], "c": ["a"], "d": ["b", "c"]}).success
    started = workflows.StartWorkflow(workflow_pb2.StartWorkflowRequest(
        workflow_id="w", workflow_data='{"k": 1}', metadata={"m": "1"}), timeout=20)
    assert started.success, started.error
    pending, ready, done = workflow_pb2.PENDING, workflow_pb2.READY, workflow_pb2.COMPLETED
    assert _statuses(started.state) == {"a": ready, "b": pending, "c": pending, "d": pending}
    assert {name: node.node_id for name, node in started.state.node_states.items()} == {
        name: name for name in "abcd"}

    for node_id, expected in (
        ("a", {"a": done, "b": ready, "c": ready, "d": pending}),
        ("b", {"a": done, "b": done, "c": ready, "d": pending}),
        ("c", {"a": done, "b": done, "c": done, "d": ready}),
        ("d", {"a": done, "b": done, "c": done, "d": done}),
    ):
        before = workflows.GetWorkflowState(
            workflow_pb2.GetWorkflowStateRequest(workflow_id="w"), timeout=20).state
        assert not before.HasField("completed_at")
        resumed = workflows.ResumeWorkflow(
            workflow_pb2.ResumeWorkflowRequest(workflow_id="w", node_id=node_id), timeout=20)
        assert _statuses(resumed.state) == expected
    assert resumed.state.HasField("completed_at")


def test_a_chain_of_10000_nodes_is_accepted_and_starts(workflows):
    chain = {f"n{n}": [f"n{n - 1}"] if n else [] for n in range(10_000)}
    assert _create(workflows, chain).success
    started = workflows.StartWorkflow(
        workflow_pb2.StartWorkflowRequest(workflow_id="w"), timeout=20)
    assert started.success and len(started.state.node_states) == 10_000


@pytest.mark.parametrize("dependencies,cycle", [
    ({"a": ["a"]}, "a -> a"),
    ({"x": ["a"], "a": ["b"], "b": ["c"], "c": ["a"], "root": []}, "a -> b -> c -> a"),
])
def test_a_cycle_is_refused_and_named(workflows, dependencies, cycle):
    response = _create(workflows, dependencies)
    assert not response.success
    assert response.error == f"workflow_cycle_detected: {cycle}"


def test_a_node_under_another_key_is_refused(workflows):
    definition = workflow_pb2.WorkflowDefinition(workflow_id="w")
    definition.nodes["a"].node_id = "b"
    response = workflows.CreateWorkflow(
        workflow_pb2.CreateWorkflowRequest(definition=definition), timeout=20)
    assert not response.success and response.error == "node 'b' is stored under the key 'a'"


def test_a_skipped_dependency_does_not_make_a_node_ready():
    """Spec 17.7: every dependency must have reached COMPLETED."""
    from coordination.workflow_service import WorkflowServiceImpl

    service = WorkflowServiceImpl()
    definition = workflow_pb2.WorkflowDefinition(workflow_id="w")
    definition.nodes["a"].node_id = "a"
    definition.nodes["b"].dependencies.append("a")
    service.CreateWorkflow(workflow_pb2.CreateWorkflowRequest(definition=definition), None)
    service.StartWorkflow(workflow_pb2.StartWorkflowRequest(workflow_id="w"), None)
    service.update_node_state("w", "a", workflow_pb2.SKIPPED)
    state = service.GetWorkflowState(workflow_pb2.GetWorkflowStateRequest(workflow_id="w"), None).state
    assert state.node_states["b"].status == workflow_pb2.PENDING


@pytest.mark.parametrize("votes", [[], [False, False]], ids=["no votes", "failing votes"])
def test_waiting_in_vain_is_a_timeout_and_never_an_approval(channel, votes):
    stub = negotiation_room_pb2_grpc.NegotiationRoomServiceStub(channel)
    stub.SubmitProposal(negotiation_room_pb2.SubmitProposalRequest(
        proposal=negotiation_room_pb2.NegotiationProposal(
            artifact_id="art", producer_id="p", requested_critics=["c0", "c1"])), timeout=20)
    for n, passed in enumerate(votes):
        stub.SubmitVote(negotiation_room_pb2.SubmitVoteRequest(
            vote=negotiation_room_pb2.NegotiationVote(
                artifact_id="art", critic_id=f"c{n}", passed=passed)), timeout=20)
    request = negotiation_room_pb2.WaitForDecisionRequest(artifact_id="art", timeout_seconds=1)
    assert _code(stub.WaitForDecision, request) == Code.DEADLINE_EXCEEDED
    found = stub.GetDecision(negotiation_room_pb2.GetDecisionRequest(artifact_id="art"), timeout=20)
    assert not found.HasField("decision")
