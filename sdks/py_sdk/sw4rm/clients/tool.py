from __future__ import annotations

from typing import Any, Iterable

from sw4rm.clients._grpc import STUBS_MISSING, load_stub


def _deadline(call: dict, req: Any) -> dict[str, float]:
    """Return the shorter of the two time limits in the policy, if it has any."""
    if not call.get("policy"):
        return {}
    timeout = req.policy.timeout
    limits = [
        limit
        for limit in (timeout.seconds + timeout.nanos / 1e9, req.policy.budget_wall_ms / 1000)
        if limit > 0
    ]
    return {"timeout": min(limits)} if limits else {}


class ToolClient:
    """Client for the SW4RM Tool Service.

    Provides methods for executing tool calls with support for both unary
    and streaming responses. Tools are executed by registered providers
    and may operate within worktree contexts.

    ``timeout`` is the deadline in seconds of a unary call whose policy sets none.

    Attributes:
        _channel: gRPC channel for service communication
        _stub: Generated gRPC stub for ToolService
    """

    def __init__(self, channel: Any, timeout: float = 30.0) -> None:
        self._channel = channel
        self._pb2, self._stub = load_stub(channel, "tool", "ToolService", timeout)

    def call(self, call: dict) -> Any:
        """Execute a unary tool call.

        ``policy.timeout`` or ``policy.budget_wall_ms``, whichever is shorter, is
        the deadline of the call. Without them it is the client's ``timeout``. The
        rest of the policy is only passed to the provider. In particular the call is
        sent once whatever ``max_retries`` says, because the client cannot know
        whether the tool is idempotent.

        Args:
            call: Dictionary with ToolCall fields (call_id, tool_name, provider_id, args, etc.)

        Returns:
            ToolFrame with result

        Raises:
            TimeoutError: From sw4rm.exceptions, if the deadline passed. The tool
                may still have done its work.
        """
        if not self._stub:
            raise RuntimeError(STUBS_MISSING)
        req = self._pb2.ToolCall(**call)
        return self._stub.Call(req, **_deadline(call, req))

    def call_stream(self, call: dict) -> Iterable[Any]:
        """Execute a streaming tool call.

        The policy counts as in :meth:`call`, but without a time limit in it the
        stream has no deadline.

        Args:
            call: Dictionary with ToolCall fields (call_id, tool_name, provider_id, args, etc.)

        Returns:
            Iterator of ToolFrame objects. It raises RPCError after the last frame
            if the provider ended the stream without ``final=True``, because the
            result is then incomplete.
        """
        if not self._stub:
            raise RuntimeError(STUBS_MISSING)
        req = self._pb2.ToolCall(**call)
        return self._stub.CallStream(req, **_deadline(call, req))

    def cancel(self, call: dict) -> Any:
        """Cancel a tool call (best effort).

        Args:
            call: Dictionary with ToolCall fields (at minimum call_id)

        Returns:
            ToolError with cancellation status
        """
        if not self._stub:
            raise RuntimeError(STUBS_MISSING)
        req = self._pb2.ToolCall(**call)
        return self._stub.Cancel(req)
