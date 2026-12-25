from __future__ import annotations

from typing import Any

from sw4rm.clients._grpc import STUBS_MISSING, load_stub


class HitlClient:
    """Client for the SW4RM Human-in-the-Loop (HITL) Service.

    Handles escalation of decisions to human operators when agent confidence
    is low, risks are high, or policy requires human approval. The service
    manages invocation requests and captures human decisions.

    ``timeout`` is how many seconds ``decide`` waits for the person. Without it
    there is no limit, unlike in the other clients: a person may take long.

    Attributes:
        _channel: gRPC channel for service communication
        _stub: Generated gRPC stub for HitlService
    """

    def __init__(self, channel: Any, timeout: float | None = None) -> None:
        self._channel = channel
        self._pb2, self._stub = load_stub(channel, "hitl", "HitlService", timeout)

    def decide(self, invocation: Any) -> Any:
        """Submit a HITL invocation for human decision.

        Args:
            invocation: A ``HitlInvocation`` message, or a dict with
                ``HitlInvocation`` fields (``reason_type`` — a
                ``HitlReasonType`` value, ``context`` — bytes,
                ``proposed_actions`` — repeated string, ``priority`` — int).

        Returns:
            HitlDecision with the human's decision (action,
            decision_payload, rationale). The action is approve, deny, modify
            or defer. Only approve is an approval.

        Raises:
            TimeoutError: From sw4rm.exceptions, if nobody decided in time. This
                and every other error is not an approval.
        """
        self._require()
        if not isinstance(invocation, self._pb2.HitlInvocation):
            invocation = self._pb2.HitlInvocation(**invocation)
        return self._stub.Decide(invocation)

    def _require(self) -> None:
        if not self._stub:
            raise RuntimeError(STUBS_MISSING)
