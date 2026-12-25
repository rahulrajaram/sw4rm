"""Every typed Python service client sends a valid request to the right RPC.

``ProtocolClient`` takes ready-made messages for any RPC; test_wire_contract.py
covers it.

The other client tests replace the generated message classes with mocks, so a
misspelled field or a wrong type would pass there. These use the real stubs and
decode the bytes that would go on the wire.
"""
from __future__ import annotations

import inspect
from datetime import timedelta

import pytest

pytest.importorskip("grpc")

from sw4rm import clients  # noqa: E402
from sw4rm.clients.activity import ActivityClient  # noqa: E402
from sw4rm.clients.connector import ConnectorClient  # noqa: E402
from sw4rm.clients.hitl import HitlClient  # noqa: E402
from sw4rm.clients.logging import LoggingClient  # noqa: E402
from sw4rm.clients.negotiation import NegotiationClient  # noqa: E402
from sw4rm.clients.reasoning import ReasoningClient  # noqa: E402
from sw4rm.clients.registry import RegistryClient  # noqa: E402
from sw4rm.clients.router import RouterClient  # noqa: E402
from sw4rm.clients.scheduler import SchedulerClient  # noqa: E402
from sw4rm.clients.scheduler_policy import SchedulerPolicyClient  # noqa: E402
from sw4rm.clients.tool import ToolClient  # noqa: E402
from sw4rm.clients.worktree import WorktreeClient  # noqa: E402
from sw4rm.protos import (  # noqa: E402
    activity_pb2,
    connector_pb2,
    hitl_pb2,
    logging_pb2,
    negotiation_pb2,
    policy_pb2,
    reasoning_pb2,
    registry_pb2,
    router_pb2,
    scheduler_pb2,
    scheduler_policy_pb2,
    tool_pb2,
    worktree_pb2,
)


class RecordingChannel:
    """Stands in for a gRPC channel: keeps the path and encoded request."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes]] = []

    def unary_unary(self, path, request_serializer, response_deserializer, **_):
        def call(request, **_):
            self.calls.append((path, request_serializer(request)))
            return response_deserializer(b"")

        return call

    unary_stream = unary_unary


TOOL_CALL = {"call_id": "c1", "tool_name": "grep", "args": b"{}", "stream": True}
BINDING = {"agent_id": "a", "repo_id": "r", "worktree_id": "w"}
MESSAGE = {"negotiation_id": "n", "from_agent": "a", "content_type": "text/plain", "payload": b"p"}
LOG_EVENT = {"agent_id": "a", "event_type": "started", "level": "INFO", "details_json": "{}"}
APPROVAL = {"reason_type": 2, "context": b"{}", "proposed_actions": ["approve"], "priority": 3}
ARTIFACT = {
    "negotiation_id": "n",
    "kind": "contract",
    "version": "v1",
    "content_type": "text/plain",
    "content": b"text",
    "created_at": "now",
}

CASES = [
    (RouterClient, "send_message",
     {"envelope": {"message_id": "m", "producer_id": "a", "message_type": 2, "payload": b"p"}},
     "router.RouterService/SendMessage",
     router_pb2.SendMessageRequest(
         msg={"message_id": "m", "producer_id": "a", "message_type": 2, "payload": b"p"})),
    (RouterClient, "stream_incoming", {"agent_id": "a"},
     "router.RouterService/StreamIncoming", router_pb2.StreamRequest(agent_id="a")),
    (RouterClient, "ack_delivery",
     {"agent_id": "a", "seq": 7, "message_id": "m", "permanent_failure": True},
     "router.RouterService/AckDelivery",
     router_pb2.DeliveryAckRequest(
         agent_id="a", seq=7, message_id="m",
         outcome=router_pb2.DELIVERY_ACK_OUTCOME_PERMANENT_FAILURE)),
    (RegistryClient, "register", {"agent_descriptor": {"agent_id": "a", "capabilities": ["x"]}},
     "registry.RegistryService/RegisterAgent",
     registry_pb2.RegisterAgentRequest(agent={"agent_id": "a", "capabilities": ["x"]})),
    (RegistryClient, "heartbeat", {"agent_id": "a", "state": 3, "health": {"cpu": "low"}},
     "registry.RegistryService/Heartbeat",
     registry_pb2.HeartbeatRequest(agent_id="a", state=3, health={"cpu": "low"})),
    (RegistryClient, "deregister", {"agent_id": "a", "reason": "done"},
     "registry.RegistryService/DeregisterAgent",
     registry_pb2.DeregisterAgentRequest(agent_id="a", reason="done")),
    (SchedulerClient, "submit_task",
     {"agent_id": "a", "task_id": "t", "priority": -19, "scope": "s", "params": b"1"},
     "scheduler.SchedulerService/SubmitTask",
     scheduler_pb2.SubmitTaskRequest(agent_id="a", task_id="t", priority=-19, scope="s",
                                     params=b"1", content_type="application/json")),
    (SchedulerClient, "request_preemption", {"agent_id": "a", "task_id": "t", "reason": "r"},
     "scheduler.SchedulerService/RequestPreemption",
     scheduler_pb2.PreemptRequest(agent_id="a", task_id="t", reason="r")),
    (SchedulerClient, "shutdown_agent",
     {"agent_id": "a", "grace_period": timedelta(milliseconds=1500)},
     "scheduler.SchedulerService/ShutdownAgent",
     scheduler_pb2.ShutdownAgentRequest(
         agent_id="a", grace_period={"seconds": 1, "nanos": 500_000_000})),
    (SchedulerClient, "poll_activity_buffer", {"agent_id": "a"},
     "scheduler.SchedulerService/PollActivityBuffer",
     scheduler_pb2.PollActivityBufferRequest(agent_id="a")),
    (SchedulerClient, "purge_activity", {"agent_id": "a", "task_ids": ["t1", "t2"]},
     "scheduler.SchedulerService/PurgeActivity",
     scheduler_pb2.PurgeActivityRequest(agent_id="a", task_ids=["t1", "t2"])),
    (SchedulerPolicyClient, "set_negotiation_policy",
     {"policy": policy_pb2.NegotiationPolicy(max_rounds=5)},
     "scheduler.SchedulerPolicyService/SetNegotiationPolicy",
     scheduler_policy_pb2.SetNegotiationPolicyRequest(policy={"max_rounds": 5})),
    (SchedulerPolicyClient, "get_negotiation_policy", {},
     "scheduler.SchedulerPolicyService/GetNegotiationPolicy",
     scheduler_policy_pb2.GetNegotiationPolicyRequest()),
    (SchedulerPolicyClient, "set_policy_profiles",
     {"profiles": [policy_pb2.PolicyProfile(name="strict")]},
     "scheduler.SchedulerPolicyService/SetPolicyProfiles",
     scheduler_policy_pb2.SetPolicyProfilesRequest(profiles=[{"name": "strict"}])),
    (SchedulerPolicyClient, "list_policy_profiles", {},
     "scheduler.SchedulerPolicyService/ListPolicyProfiles",
     scheduler_policy_pb2.ListPolicyProfilesRequest()),
    (SchedulerPolicyClient, "get_effective_policy", {"negotiation_id": "n"},
     "scheduler.SchedulerPolicyService/GetEffectivePolicy",
     scheduler_policy_pb2.GetEffectivePolicyRequest(negotiation_id="n")),
    (SchedulerPolicyClient, "submit_evaluation",
     {"negotiation_id": "n", "report": policy_pb2.EvaluationReport(from_agent="a")},
     "scheduler.SchedulerPolicyService/SubmitEvaluation",
     scheduler_policy_pb2.SubmitEvaluationRequest(
         negotiation_id="n", report={"from_agent": "a"})),
    (SchedulerPolicyClient, "hitl_action",
     {"negotiation_id": "n", "action": "approve", "rationale": "ok"},
     "scheduler.SchedulerPolicyService/HitlAction",
     scheduler_policy_pb2.HitlActionRequest(
         negotiation_id="n", action="approve", rationale="ok")),
    (ToolClient, "call", {"call": TOOL_CALL}, "tool.ToolService/Call",
     tool_pb2.ToolCall(**TOOL_CALL)),
    (ToolClient, "call_stream", {"call": TOOL_CALL}, "tool.ToolService/CallStream",
     tool_pb2.ToolCall(**TOOL_CALL)),
    (ToolClient, "cancel", {"call": TOOL_CALL}, "tool.ToolService/Cancel",
     tool_pb2.ToolCall(**TOOL_CALL)),
    (NegotiationClient, "open",
     {"negotiation_id": "n", "correlation_id": "c", "topic": "t", "participants": ["a", "b"],
      "intensity": 2, "debate_timeout_seconds": 30},
     "negotiation.NegotiationService/Open",
     negotiation_pb2.NegotiationOpen(
         negotiation_id="n", correlation_id="c", topic="t", participants=["a", "b"],
         intensity=2, debate_timeout={"seconds": 30})),
    (NegotiationClient, "propose", MESSAGE, "negotiation.NegotiationService/Propose",
     negotiation_pb2.Proposal(**MESSAGE)),
    (NegotiationClient, "counter", MESSAGE, "negotiation.NegotiationService/Counter",
     negotiation_pb2.CounterProposal(**MESSAGE)),
    (NegotiationClient, "evaluate",
     {"negotiation_id": "n", "from_agent": "a", "confidence_score": 0.5, "notes": "x"},
     "negotiation.NegotiationService/Evaluate",
     negotiation_pb2.Evaluation(
         negotiation_id="n", from_agent="a", confidence_score=0.5, notes="x")),
    (NegotiationClient, "decide",
     {"negotiation_id": "n", "decided_by": "a", "content_type": "text/plain", "result": b"r"},
     "negotiation.NegotiationService/Decide",
     negotiation_pb2.Decision(
         negotiation_id="n", decided_by="a", content_type="text/plain", result=b"r")),
    (NegotiationClient, "abort", {"negotiation_id": "n", "reason": "r"},
     "negotiation.NegotiationService/Abort",
     negotiation_pb2.AbortRequest(negotiation_id="n", reason="r")),
    (WorktreeClient, "bind", BINDING, "worktree.WorktreeService/Bind",
     worktree_pb2.BindRequest(**BINDING)),
    (WorktreeClient, "unbind", {"agent_id": "a"}, "worktree.WorktreeService/Unbind",
     worktree_pb2.UnbindRequest(agent_id="a")),
    (WorktreeClient, "status", {"agent_id": "a"}, "worktree.WorktreeService/Status",
     worktree_pb2.StatusRequest(agent_id="a")),
    (WorktreeClient, "request_switch",
     {"agent_id": "a", "target_worktree_id": "w", "requires_hitl": True},
     "worktree.WorktreeService/RequestSwitch",
     worktree_pb2.SwitchRequest(agent_id="a", target_worktree_id="w", requires_hitl=True)),
    (WorktreeClient, "approve_switch",
     {"agent_id": "a", "target_worktree_id": "w", "ttl_ms": 500},
     "worktree.WorktreeService/ApproveSwitch",
     worktree_pb2.SwitchApprove(agent_id="a", target_worktree_id="w", ttl_ms=500)),
    (WorktreeClient, "reject_switch", {"agent_id": "a", "reason": "r"},
     "worktree.WorktreeService/RejectSwitch",
     worktree_pb2.SwitchReject(agent_id="a", reason="r")),
    (HitlClient, "decide", {"invocation": APPROVAL}, "hitl.HitlService/Decide",
     hitl_pb2.HitlInvocation(**APPROVAL)),
    (LoggingClient, "ingest", {"event": LOG_EVENT}, "logging.LoggingService/Ingest",
     logging_pb2.LogEvent(**LOG_EVENT)),
    (ConnectorClient, "register_provider",
     {"provider_id": "p", "tools": [{"tool_name": "grep", "idempotent": True}]},
     "connector.ConnectorService/RegisterProvider",
     connector_pb2.ProviderRegisterRequest(
         provider_id="p", tools=[{"tool_name": "grep", "idempotent": True}])),
    (ConnectorClient, "describe_tools", {"provider_id": "p"},
     "connector.ConnectorService/DescribeTools",
     connector_pb2.DescribeToolsRequest(provider_id="p")),
    (ReasoningClient, "check_parallelism", {"scope_a": "x", "scope_b": "y"},
     "reasoning.ReasoningProxy/CheckParallelism",
     reasoning_pb2.ParallelismCheckRequest(scope_a="x", scope_b="y")),
    (ReasoningClient, "evaluate_debate",
     {"negotiation_id": "n", "proposal_a": "x", "proposal_b": "y", "intensity": "high"},
     "reasoning.ReasoningProxy/EvaluateDebate",
     reasoning_pb2.DebateEvaluateRequest(
         negotiation_id="n", proposal_a="x", proposal_b="y", intensity="high")),
    (ReasoningClient, "summarize",
     {"session_id": "s", "segments": [{"kind": "note", "content": "hi", "seq": "4"}]},
     "reasoning.ReasoningProxy/Summarize",
     reasoning_pb2.SummarizeRequest(
         session_id="s", segments=[{"kind": "note", "content": "hi", "seq": 4}],
         max_tokens=256, mode="rolling")),
    (ActivityClient, "append_artifact", ARTIFACT, "activity.ActivityService/AppendArtifact",
     activity_pb2.AppendArtifactRequest(artifact=ARTIFACT)),
    (ActivityClient, "list_artifacts", {"negotiation_id": "n", "kind": "contract"},
     "activity.ActivityService/ListArtifacts",
     activity_pb2.ListArtifactsRequest(negotiation_id="n", kind="contract")),
]


@pytest.mark.parametrize(
    "client_type, method, arguments, rpc, expected",
    CASES,
    ids=[f"{case[0].__name__}.{case[1]}" for case in CASES],
)
def test_request_on_the_wire(client_type, method, arguments, rpc, expected) -> None:
    channel = RecordingChannel()
    getattr(client_type(channel), method)(**arguments)

    [(path, encoded)] = channel.calls
    assert path == f"/sw4rm.{rpc}"
    assert type(expected).FromString(encoded) == expected


def test_every_client_method_is_covered() -> None:
    # These run locally and send nothing, except ProtocolClient (see above).
    others = {"HandoffClient", "NegotiationRoomClient", "WorkflowClient", "ProtocolClient"}
    exported = {name for name in clients.__all__ if name.endswith("Client")}
    assert others < exported
    methods = {
        (getattr(clients, client), name)
        for client in exported - others
        for name, _ in inspect.getmembers(getattr(clients, client), callable)
        if not name.startswith("_")
    }
    assert methods == {(case[0], case[1]) for case in CASES}
