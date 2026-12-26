# Copyright 2025 Rahul Rajaram
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
Handoff Service gRPC Server Implementation.

This module provides the gRPC server implementation for the HandoffService,
enabling distributed agent-to-agent task handoffs with centralized state.

The service maintains:
- Handoff requests indexed by request_id
- Pending handoffs indexed by target agent_id
- Handoff status tracking (pending, accepted, rejected, completed, expired)

Example usage:
    from coordination.handoff_service import HandoffServiceImpl
    from sw4rm.protos import handoff_pb2_grpc

    server = grpc.server(futures.ThreadPoolExecutor(max_workers=10))
    handoff_pb2_grpc.add_HandoffServiceServicer_to_server(
        HandoffServiceImpl(), server
    )
"""

import logging
import threading
import time
from typing import Callable, Dict, Optional

import grpc

from sw4rm.protos import handoff_pb2, handoff_pb2_grpc, common_pb2

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s'
)
logger = logging.getLogger(__name__)

# A client refuses responses above 4 MiB, so a request above this size could be
# stored but never fetched by its target.
MAX_REQUEST_BYTES = 4 * 1024 * 1024 - 64 * 1024


class HandoffServiceImpl(handoff_pb2_grpc.HandoffServiceServicer):
    """
    gRPC server implementation for HandoffService.

    Provides centralized handoff coordination for distributed agent deployments.
    Thread-safe implementation using RLock for all state mutations.

    State storage:
    - requests: Dict[request_id, HandoffRequest] - all handoff requests
    - responses: Dict[request_id, HandoffResponse] - responses for completed handoffs
    - pending_by_agent: Dict[agent_id, Dict[request_id, None]] - pending handoffs per agent
    - status: Dict[request_id, HandoffStatus] - current status of each handoff
    """

    def __init__(self, caller: Callable[[], Optional[str]] = lambda: None):
        """Initialize the handoff service with empty state.

        `caller` returns the verified ID of the agent that makes the current
        call, or None if there is nothing to check.
        """
        self._caller = caller
        self._lock = threading.RLock()
        self._requests: Dict[str, handoff_pb2.HandoffRequest] = {}
        self._responses: Dict[str, handoff_pb2.HandoffResponse] = {}
        self._pending_by_agent: Dict[str, Dict[str, None]] = {}  # oldest first
        self._status: Dict[str, int] = {}  # HandoffStatus enum values
        # When a request stops waiting for acceptance; absent without a timeout
        self._deadline: Dict[str, float] = {}
        logger.info("HandoffService initialized")

    def _expire(self, request_id: str) -> None:
        """Mark a request that nobody accepted within its timeout as EXPIRED."""
        deadline = self._deadline.get(request_id)
        if (
            deadline is not None
            and time.monotonic() >= deadline
            and self._status[request_id] == handoff_pb2.HandoffStatus.PENDING
        ):
            self._status[request_id] = handoff_pb2.HandoffStatus.EXPIRED
            self._remove_pending(request_id)
            logger.info(f"Handoff expired: {request_id[:256]!r}")

    def _remove_pending(self, request_id: str) -> None:
        self._pending_by_agent[self._requests[request_id].to_agent].pop(request_id, None)

    def RequestHandoff(
        self,
        request: handoff_pb2.HandoffRequest,
        context: grpc.ServicerContext
    ) -> common_pb2.Empty:
        """
        Request a handoff to another agent.

        Creates a new handoff request and adds it to the pending queue for
        the target agent. The handoff remains in PENDING status until the
        target accepts or rejects it, or until its timeout passes and it is
        EXPIRED. Without a timeout it does not expire.

        Args:
            request: HandoffRequest containing from_agent, to_agent, reason,
                    context_snapshot, and other handoff parameters
            context: gRPC context

        Returns:
            Empty response on success

        Raises:
            ALREADY_EXISTS: If a request with the same request_id exists
            INVALID_ARGUMENT: If request_id, from_agent, or to_agent is empty,
                or the request is too large for its target to receive
        """
        request_id = request.request_id
        from_agent = request.from_agent
        to_agent = request.to_agent

        # Validate required fields
        if not request_id:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("request_id is required")
            return common_pb2.Empty()

        if not from_agent:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("from_agent is required")
            return common_pb2.Empty()

        if not to_agent:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("to_agent is required")
            return common_pb2.Empty()

        if request.ByteSize() > MAX_REQUEST_BYTES:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(
                f"OVERSIZE_PAYLOAD: the request has {request.ByteSize()} bytes, "
                f"the limit is {MAX_REQUEST_BYTES}"
            )
            return common_pb2.Empty()

        with self._lock:
            if request_id in self._requests:
                context.set_code(grpc.StatusCode.ALREADY_EXISTS)
                context.set_details(f"Handoff request '{request_id}' already exists")
                return common_pb2.Empty()

            # Store the request
            self._requests[request_id] = request
            self._status[request_id] = handoff_pb2.HandoffStatus.PENDING
            timeout = request.timeout.seconds + request.timeout.nanos / 1e9
            if timeout > 0:
                self._deadline[request_id] = time.monotonic() + timeout

            # Add to pending queue for target agent
            self._pending_by_agent.setdefault(to_agent, {})[request_id] = None

            logger.info(
                f"Handoff requested: {request_id[:256]!r} from {from_agent[:256]!r} "
                f"to {to_agent[:256]!r}"
            )

        return common_pb2.Empty()

    def AcceptHandoff(
        self,
        request: handoff_pb2.HandoffResponse,
        context: grpc.ServicerContext
    ) -> common_pb2.Empty:
        """
        Accept a pending handoff request.

        Marks the handoff as ACCEPTED and stores the response. Removes the
        handoff from the pending queue for the target agent.

        Args:
            request: HandoffResponse with request_id and accepting_agent
            context: gRPC context

        Returns:
            Empty response on success

        Raises:
            NOT_FOUND: If no request exists with the given request_id
            PERMISSION_DENIED: If another agent than the target answers
            FAILED_PRECONDITION: If the handoff is not in PENDING status
        """
        request_id = request.request_id

        with self._lock:
            if request_id not in self._requests:
                context.set_code(grpc.StatusCode.NOT_FOUND)
                context.set_details(f"Handoff request '{request_id}' not found")
                return common_pb2.Empty()

            self._expire(request_id)
            current_status = self._status.get(request_id)
            if current_status != handoff_pb2.HandoffStatus.PENDING:
                context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
                context.set_details(
                    f"Handoff '{request_id}' is not in PENDING status"
                )
                return common_pb2.Empty()

            if request.accepting_agent != self._requests[request_id].to_agent:
                context.set_code(grpc.StatusCode.PERMISSION_DENIED)
                context.set_details(f"Only the target of handoff '{request_id}' can accept it")
                return common_pb2.Empty()

            # Update status and store response
            self._status[request_id] = handoff_pb2.HandoffStatus.ACCEPTED

            # Create and store the response
            response = handoff_pb2.HandoffResponse(
                request_id=request_id,
                accepted=True,
                accepting_agent=request.accepting_agent or "",
                rejection_reason=""
            )
            self._responses[request_id] = response

            self._remove_pending(request_id)

            logger.info(
                f"Handoff accepted: {request_id[:256]!r} by {request.accepting_agent[:256]!r}"
            )

        return common_pb2.Empty()

    def RejectHandoff(
        self,
        request: handoff_pb2.HandoffResponse,
        context: grpc.ServicerContext
    ) -> common_pb2.Empty:
        """
        Reject a pending handoff request.

        Marks the handoff as REJECTED and stores the response with the
        rejection reason. Removes the handoff from the pending queue.

        Args:
            request: HandoffResponse with request_id and rejection_reason
            context: gRPC context

        Returns:
            Empty response on success

        Raises:
            NOT_FOUND: If no request exists with the given request_id
            PERMISSION_DENIED: If another agent than the target answers
            FAILED_PRECONDITION: If the handoff is not in PENDING status
        """
        request_id = request.request_id

        with self._lock:
            if request_id not in self._requests:
                context.set_code(grpc.StatusCode.NOT_FOUND)
                context.set_details(f"Handoff request '{request_id}' not found")
                return common_pb2.Empty()

            self._expire(request_id)
            current_status = self._status.get(request_id)
            if current_status != handoff_pb2.HandoffStatus.PENDING:
                context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
                context.set_details(
                    f"Handoff '{request_id}' is not in PENDING status"
                )
                return common_pb2.Empty()

            # The contract has no field for who rejects, so it may be unset here.
            # The caller's identity, if there is one, is checked in any case.
            to_agent = self._requests[request_id].to_agent
            if request.accepting_agent not in ("", to_agent) or self._caller() not in (None, to_agent):
                context.set_code(grpc.StatusCode.PERMISSION_DENIED)
                context.set_details(f"Only the target of handoff '{request_id}' can reject it")
                return common_pb2.Empty()

            # Update status and store response
            self._status[request_id] = handoff_pb2.HandoffStatus.REJECTED

            response = handoff_pb2.HandoffResponse(
                request_id=request_id,
                accepted=False,
                accepting_agent="",
                rejection_reason=request.rejection_reason or "Rejected"
            )
            self._responses[request_id] = response

            self._remove_pending(request_id)

            logger.info(
                f"Handoff rejected: {request_id[:256]!r}, "
                f"reason: {request.rejection_reason[:256]!r}"
            )

        return common_pb2.Empty()

    def GetPendingHandoffs(
        self,
        request: handoff_pb2.GetPendingHandoffsRequest,
        context: grpc.ServicerContext
    ) -> handoff_pb2.GetPendingHandoffsResponse:
        """
        Get all pending handoff requests for an agent.

        Returns all handoff requests that are in PENDING status and
        addressed to the specified agent, oldest first. If they do not all fit
        in one response, the rest follows once the first ones are answered.

        Args:
            request: GetPendingHandoffsRequest with agent_id
            context: gRPC context

        Returns:
            GetPendingHandoffsResponse with list of pending HandoffRequests
        """
        agent_id = request.agent_id

        with self._lock:
            pending_requests = []
            size = 0
            for request_id in list(self._pending_by_agent.get(agent_id, ())):
                self._expire(request_id)
                if self._status[request_id] != handoff_pb2.HandoffStatus.PENDING:
                    continue
                size += self._requests[request_id].ByteSize() + 8  # with tag and length
                if pending_requests and size > MAX_REQUEST_BYTES:
                    break
                pending_requests.append(self._requests[request_id])

            logger.debug(
                f"GetPendingHandoffs for {agent_id[:256]!r}: {len(pending_requests)} pending"
            )

        return handoff_pb2.GetPendingHandoffsResponse(
            pending_requests=pending_requests
        )

    def CompleteHandoff(
        self,
        request: handoff_pb2.CompleteHandoffRequest,
        context: grpc.ServicerContext
    ) -> handoff_pb2.CompleteHandoffResponse:
        """
        Complete or expire a handoff.

        COMPLETED follows ACCEPTED, once the receiving agent has processed the
        handoff. EXPIRED follows PENDING, when nobody accepted in time; it also
        succeeds if the handoff is EXPIRED already. Any other change is refused
        with success=False.

        Args:
            request: CompleteHandoffRequest with request_id and status
            context: gRPC context

        Returns:
            CompleteHandoffResponse with success flag and message

        Raises:
            PERMISSION_DENIED: If the caller is known and not one of the
                handoff's two agents
        """
        request_id = request.request_id
        new_status = request.status

        with self._lock:
            if request_id not in self._requests:
                return handoff_pb2.CompleteHandoffResponse(
                    success=False,
                    message=f"Handoff request '{request_id}' not found"
                )

            handoff = self._requests[request_id]
            if self._caller() not in (None, handoff.from_agent, handoff.to_agent):
                context.set_code(grpc.StatusCode.PERMISSION_DENIED)
                context.set_details(f"Only the two agents of handoff '{request_id}' can complete it")
                return handoff_pb2.CompleteHandoffResponse()

            self._expire(request_id)
            current_status = self._status[request_id]
            if (current_status, new_status) not in (
                (handoff_pb2.HandoffStatus.ACCEPTED, handoff_pb2.HandoffStatus.COMPLETED),
                (handoff_pb2.HandoffStatus.PENDING, handoff_pb2.HandoffStatus.EXPIRED),
                (handoff_pb2.HandoffStatus.EXPIRED, handoff_pb2.HandoffStatus.EXPIRED),
            ):
                return handoff_pb2.CompleteHandoffResponse(
                    success=False,
                    message=(
                        f"Handoff '{request_id}' is "
                        f"{handoff_pb2.HandoffStatus.Name(current_status)}; only an ACCEPTED "
                        "handoff can be COMPLETED and only a PENDING one can be EXPIRED"
                    ),
                )
            self._status[request_id] = new_status
            self._remove_pending(request_id)
            status_name = handoff_pb2.HandoffStatus.Name(new_status)
            logger.info(
                f"Handoff completed: {request_id[:256]!r} with status {status_name}"
            )

        return handoff_pb2.CompleteHandoffResponse(
            success=True,
            message=f"Handoff '{request_id}' marked as {status_name}"
        )

    # Additional helper methods for service management

    def get_handoff_status(self, request_id: str) -> Optional[int]:
        """Get the current status of a handoff (internal use)."""
        with self._lock:
            if request_id in self._status:
                self._expire(request_id)
            return self._status.get(request_id)

    def get_handoff_response(self, request_id: str) -> Optional[handoff_pb2.HandoffResponse]:
        """Get the response for a handoff if available (internal use)."""
        with self._lock:
            return self._responses.get(request_id)

    def clear_all(self) -> None:
        """Clear all handoff data (for testing)."""
        with self._lock:
            self._requests.clear()
            self._responses.clear()
            self._pending_by_agent.clear()
            self._status.clear()
            self._deadline.clear()
            logger.info("HandoffService state cleared")
