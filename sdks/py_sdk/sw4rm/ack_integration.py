from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from typing import Any, Dict, Deque, Optional, Callable, List
from dataclasses import dataclass

from .clients.router import RouterClient
from .activity_buffer import (
    _ACK_STAGE_FAILED,
    FINISHED_ACK_STAGES,
    PersistentActivityBuffer,
    _stage_number,
)
from .exceptions import BufferFullError
from .persistence import PersistentActivityRecord
from .acks import build_ack_envelope
from .error_mapping import ErrorCodeMapper, DEFAULT_MAPPER
from . import constants as C

logger = logging.getLogger(__name__)


# The router or the channel refused these before anything was delivered.
_REFUSED_STATUS = {
    "INVALID_ARGUMENT", "FAILED_PRECONDITION", "OUT_OF_RANGE", "NOT_FOUND", "UNIMPLEMENTED",
    "PERMISSION_DENIED", "UNAUTHENTICATED", "RESOURCE_EXHAUSTED",
}


def _was_not_sent(error: Exception) -> bool:
    """Whether a failed send certainly delivered nothing."""
    code = getattr(error, "code", None)
    if callable(code):
        return getattr(code(), "name", "") in _REFUSED_STATUS
    return isinstance(error, (ValueError, TypeError, ConnectionRefusedError))


def _read_ack(payload: Any, content_type: Optional[str]) -> Dict[str, Any]:
    """Return the fields of an ``Ack`` payload."""
    if not isinstance(payload, bytes):
        return payload
    # No protobuf Ack starts with a brace. The router tells them apart like this too.
    if content_type is None or "json" in content_type.lower() or payload.startswith(b"{"):
        return json.loads(payload)
    from .protos import common_pb2

    try:
        ack = common_pb2.Ack.FromString(payload)
    except Exception as e:  # DecodeError is not a ValueError
        raise ValueError(f"not a protobuf Ack: {e}") from e
    return {
        "ack_for_message_id": ack.ack_for_message_id,
        "ack_stage": ack.ack_stage,
        "error_code": ack.error_code,
        "note": ack.note,
    }


def _is_expired(envelope: Dict[str, Any]) -> bool:
    """Whether ``ttl_ms`` has passed since the envelope's own timestamp."""
    ttl_ms = envelope.get("ttl_ms") or 0
    sent = envelope.get("timestamp")
    if not ttl_ms or not sent:
        return False
    if isinstance(sent, dict):
        seconds, nanos = sent.get("seconds", 0), sent.get("nanos", 0)
    else:
        seconds, nanos = getattr(sent, "seconds", 0), getattr(sent, "nanos", 0)
    return bool(seconds) and time.time() * 1000 > int(seconds) * 1000 + nanos / 1e6 + int(ttl_ms)


@dataclass
class SendResult:
    """Result of sending a message with ACK tracking.

    ``accepted`` is the router's answer and says nothing about the receiver.
    ``success`` means that the router answered. From
    :meth:`MessageProcessor.process_message` it means that the message was handled.
    """
    success: bool
    message_id: str
    accepted: bool
    reason: str = ""
    activity_record: Optional[PersistentActivityRecord] = None


class ACKLifecycleManager:
    """Manages ACK lifecycle integration with router responses and activity buffer.

    The manager turns on ``evict_finished`` for its buffer: every handled message
    adds several records, so a full buffer must be able to drop finished ones.

    A sent message stays unfinished until the receiver's ACK arrives. The
    reference router delivers ACKs only to a producer that has opened a stream,
    so read ``stream_incoming`` and pass ACKs to :meth:`process_incoming_ack`. After
    ``ack_timeout_seconds`` without RECEIVED, :meth:`reconcile_acks` marks a
    message TIMED_OUT, and so does a send that finds the buffer full.
    """

    def __init__(
        self,
        router_client: RouterClient,
        activity_buffer: PersistentActivityBuffer,
        agent_id: str,
        *,
        auto_ack: bool = True,
        ack_timeout_seconds: Optional[int] = None,
        error_mapper: Optional[ErrorCodeMapper] = None
    ):
        self.router = router_client
        self.buffer = activity_buffer
        self.buffer.evict_finished = True
        self.agent_id = agent_id
        self.auto_ack = auto_ack
        # Spec default ACK timeout is 10s; align with spec for symmetry
        self.ack_timeout_seconds = ack_timeout_seconds or 10
        self.error_mapper = error_mapper or DEFAULT_MAPPER
        # Timed out, but not yet returned by reconcile_acks. Bounded, as nobody may call it.
        self._timed_out: Deque[PersistentActivityRecord] = deque(maxlen=10_000)

    def send_message_with_ack(self, envelope: Dict[str, Any]) -> SendResult:
        """Send a message and track it until its receiver acknowledges it.

        The record is saved before the send. If the router refuses, the message
        is REJECTED. If the send fails in a way that may still have delivered
        the message, its record stays unfinished, so that ``reconcile()`` on the
        buffer finds it, also after a restart.
        """
        return self._send_tracked(envelope)

    def _send_tracked(
        self, envelope: Dict[str, Any], received_update: Optional[Dict[str, Any]] = None
    ) -> SendResult:
        """Send and track an envelope.

        ``received_update`` marks the envelope as our ACK for a received message
        and holds the update for that message's own record. Such an ACK is sent
        even if the buffer has no room to track it.

        A router failure is reported in the result. A failure to save activity
        raises: the records keep the router's answer and the next save retries.
        """
        message_id = envelope.get("message_id", "")
        activity_record = None

        try:
            activity_record = self._record_outgoing(envelope)
        except BufferFullError as e:
            if received_update is None:
                return SendResult(
                    success=False, message_id=message_id, accepted=False, reason=str(e)
                )
            logger.warning("Sending ACK %s untracked: %s", message_id, e)
        if received_update is None:
            self.buffer.flush()  # A crash during the send must not lose it.

        try:
            response = self.router.send_message(envelope)
        except Exception as e:
            sent = False
            accepted = False
            reason = str(e)
            # Nobody reconciles our ACKs, so theirs is always final.
            final = received_update is not None or _was_not_sent(e)
            stage = _ACK_STAGE_FAILED if final else C.ACK_STAGE_UNSPECIFIED
            error_code = self.error_mapper.map_exception(e)
        else:
            sent = True
            accepted = getattr(response, 'accepted', False)
            reason = getattr(response, 'reason', '')
            if not accepted:
                stage, error_code = C.REJECTED, C.VALIDATION_ERROR
            else:
                # Nobody acknowledges our ACKs, so the router's answer finishes those.
                stage = C.FULFILLED if received_update is not None else C.ACK_STAGE_UNSPECIFIED
                error_code = C.ERROR_CODE_UNSPECIFIED

        # Without auto_ack the caller finishes the records of its own messages.
        record_outcome = activity_record is not None and (
            self.auto_ack or received_update is not None or not sent
        )
        if record_outcome:
            self._ack_record(activity_record, stage, error_code, reason)
        if received_update is not None:
            self._update_received(received_update, accepted, reason)
        if record_outcome or received_update is not None:
            self.buffer.flush()

        return SendResult(
            success=sent,
            message_id=message_id,
            accepted=accepted,
            reason=reason,
            activity_record=activity_record,
        )

    def _record_outgoing(self, envelope: Dict[str, Any]) -> PersistentActivityRecord:
        """Record a message. If there is no room, first time out what is overdue."""
        try:
            return self.buffer.record_outgoing(envelope)
        except BufferFullError:
            timed_out = self._time_out_overdue(self._limit_ms())
            if not timed_out:
                raise
            self._timed_out.extend(timed_out)
            return self.buffer.record_outgoing(envelope)

    def _limit_ms(self) -> int:
        """The time before which a message must have been sent to be overdue."""
        return int(time.time() * 1000) - int(self.ack_timeout_seconds * 1000)

    def _time_out_overdue(self, limit: int) -> List[PersistentActivityRecord]:
        """Mark sent messages TIMED_OUT that nobody received in time (spec 11)."""
        overdue = [
            record for record in self.get_unacked_outgoing()
            if record.ack_stage == C.ACK_STAGE_UNSPECIFIED and record.ts_ms < limit
        ]
        for record in overdue:
            note = f"no RECEIVED within {self.ack_timeout_seconds} s"
            if record.ack_note:
                note = f"{note} ({record.ack_note})"
            self._ack_record(record, C.TIMED_OUT, C.ACK_TIMEOUT, note)
        return overdue

    def _ack_record(
        self, record: PersistentActivityRecord, stage: int, error_code: int, note: str
    ) -> None:
        """Acknowledge one of our own records through the buffer, which saves it."""
        self.buffer.ack({
            "ack_for_message_id": record.message_id,
            "ack_stage": stage,
            "error_code": error_code,
            "note": note,
        })

    def _update_received(self, update: Dict[str, Any], accepted: bool, reason: str) -> None:
        """Move a received message's own record to the stage we acknowledged.

        A final stage is recorded even if the router did not take the ACK: our
        handling is over, and an unreachable router must not fill the buffer.
        """
        if not accepted:
            if update["ack_stage"] not in FINISHED_ACK_STAGES:
                return
            problem = f"ACK not accepted: {reason}"
            note = update["note"]
            update = {**update, "note": f"{note} ({problem})" if note else problem}
        self.buffer.ack(update)

    def process_incoming_ack(self, envelope: Dict[str, Any]) -> Optional[PersistentActivityRecord]:
        """Process an incoming ACK message and update activity records.

        The payload is an ``Ack`` as JSON or protobuf. Returns None if the
        envelope is not an ACK or names no message that we sent and still
        track. Raises ValueError if the ACK cannot be read.
        """
        if envelope.get("message_type") != C.ACKNOWLEDGEMENT:
            return None

        try:
            ack_data = _read_ack(envelope.get("payload", b""), envelope.get("content_type"))
            message_id = ack_data["ack_for_message_id"]
            if not message_id:
                raise ValueError("ack_for_message_id is empty")
            record = self.buffer.get(str(message_id))
            if record is None or record.direction != "out":
                logger.info("ACK for %s matches no message that was sent", message_id)
                return None
            updated_record = self.buffer.ack(ack_data)
        except (ValueError, TypeError, KeyError, AttributeError) as e:
            raise ValueError(f"unusable ACK payload: {e!r}") from e

        if updated_record:
            self.buffer.flush()
        return updated_record

    def send_ack(self, ack_for_message_id: str, stage: int, error_code: int = C.ERROR_CODE_UNSPECIFIED, note: str = "") -> SendResult:
        """Send an ACK message for a received message.

        The received message's own record moves to ``stage`` once the router
        accepts the ACK. A final stage is recorded either way, with a note if
        the ACK was not accepted; check the result to retry it.
        """
        stage = _stage_number(stage)
        ack_envelope = build_ack_envelope(
            producer_id=self.agent_id,
            ack_for_message_id=ack_for_message_id,
            ack_stage=stage,
            error_code=error_code,
            note=note
        )
        
        return self._send_tracked(
            ack_envelope,
            {
                "ack_for_message_id": ack_for_message_id,
                "ack_stage": stage,
                "error_code": error_code,
                "note": note,
            },
        )

    def get_unacked_outgoing(self) -> List[PersistentActivityRecord]:
        """Get outgoing messages that need ACK reconciliation."""
        return [
            record for record in self.buffer.unacked()
            if record.direction == "out"
        ]

    def get_pending_acks(self) -> List[PersistentActivityRecord]:
        """Get incoming messages that still need ACKs to be sent."""
        return [
            record for record in self.buffer.unacked()
            if record.direction == "in" and record.ack_stage in (C.ACK_STAGE_UNSPECIFIED, C.RECEIVED)
        ]

    def reconcile_acks(self) -> List[PersistentActivityRecord]:
        """Find messages that may need retry or follow-up ACKs.

        A sent message without RECEIVED in time becomes TIMED_OUT and is
        returned once. Call this regularly; nothing else runs the timer.
        """
        limit = self._limit_ms()
        found = self._time_out_overdue(limit)
        if found:
            self.buffer.flush()
        while self._timed_out:
            found.append(self._timed_out.popleft())
        return found + [record for record in self.buffer.unacked() if record.ts_ms < limit]

    def auto_ack_received(self, envelope: Dict[str, Any]) -> SendResult:
        """Automatically send RECEIVED ACK for incoming message."""
        message_id = envelope.get("message_id", "")
        
        # Record incoming message first. Tracking is advisory (spec section 10):
        # a full buffer must not stop the message from being handled.
        try:
            self.buffer.record_incoming(envelope)
        except BufferFullError as e:
            logger.warning("Handling message %s untracked: %s", message_id, e)
        
        # Send RECEIVED ACK
        return self.send_ack(message_id, C.RECEIVED)

    def auto_ack_read(self, message_id: str) -> SendResult:
        """Send READ ACK to indicate message has been processed."""
        return self.send_ack(message_id, C.READ)

    def auto_ack_fulfilled(self, message_id: str, note: str = "") -> SendResult:
        """Send FULFILLED ACK to indicate successful processing."""
        return self.send_ack(message_id, C.FULFILLED, note=note)

    def auto_ack_rejected(self, message_id: str, reason: str = "", error_code: int = C.VALIDATION_ERROR) -> SendResult:
        """Send REJECTED ACK to indicate processing rejection."""
        return self.send_ack(message_id, C.REJECTED, error_code=error_code, note=reason)

    def auto_ack_failed(self, message_id: str, error: Exception) -> SendResult:
        """Send FAILED ACK to indicate processing failure."""
        error_code = self.error_mapper.map_exception(error)
        return self.send_ack(message_id, _ACK_STAGE_FAILED, error_code=error_code, note=str(error))


class MessageProcessor:
    """High-level message processor with automatic ACK handling."""

    def __init__(self, ack_manager: ACKLifecycleManager):
        self.ack_manager = ack_manager
        self._message_handlers: Dict[int, Callable[[Dict[str, Any]], Any]] = {}
        self._default_handler: Optional[Callable[[Dict[str, Any]], Any]] = None
        self._running: Dict[str, str] = {}  # message ID or token -> message ID
        self._running_lock = threading.Lock()

    def register_handler(self, message_type: int, handler: Callable[[Dict[str, Any]], Any]) -> None:
        """Register a handler for a specific message type."""
        self._message_handlers[message_type] = handler

    def set_default_handler(self, handler: Callable[[Dict[str, Any]], Any]) -> None:
        """Set a default handler for unregistered message types."""
        self._default_handler = handler

    def process_message(self, envelope: Dict[str, Any]) -> SendResult:
        """Process an incoming message with automatic ACK handling.

        A handler error is answered with a FAILED ACK, and a message whose
        ``ttl_ms`` has passed with ttl_expired. The result's ``success`` is then
        False. A failure to save activity raises instead, because it says
        nothing about the message.

        A repeated message, or another one with the same idempotency token, does
        not run the handler again: the recorded outcome is sent again if the
        first one was fulfilled or rejected. After a failure it does run again.
        """
        message_type = envelope.get("message_type", C.MESSAGE_TYPE_UNSPECIFIED)
        message_id = envelope.get("message_id", "")

        # Never answer an ACK with an ACK, even a malformed one: two agents
        # would keep acknowledging each other forever.
        if message_type == C.ACKNOWLEDGEMENT:
            try:
                self.ack_manager.process_incoming_ack(envelope)
            except ValueError as e:
                logger.warning("Ignoring unusable ACK %s: %s", message_id, e)
                return SendResult(success=False, message_id=message_id, accepted=False, reason=str(e))
            return SendResult(success=True, message_id=message_id, accepted=True, reason="ACK processed")

        token = envelope.get("idempotency_token", "")
        repeated = self._repeat_outcome(message_id, token)
        if repeated is not None:
            return repeated
        keys = [key for key in (message_id and f"id:{message_id}", token and f"token:{token}") if key]
        with self._running_lock:
            first = next((self._running[key] for key in keys if key in self._running), None)
            if first is None:
                self._running.update(dict.fromkeys(keys, message_id))
        if first is not None:
            if first != message_id:
                self.ack_manager.auto_ack_rejected(
                    message_id, f"{first} is still being processed", C.ALREADY_IN_PROGRESS
                )
            return SendResult(
                success=False, message_id=message_id, accepted=False,
                reason=f"ALREADY_IN_PROGRESS: {first} is still being processed",
            )
        try:  # The first one may have finished since the check above.
            return self._repeat_outcome(message_id, token) or self._process_new(
                envelope, message_type, message_id
            )
        finally:
            with self._running_lock:
                for key in keys:
                    self._running.pop(key, None)

    def _repeat_outcome(self, message_id: str, token: str) -> Optional[SendResult]:
        """Answer a duplicate of finished work. Returns None for new work."""
        buffer = self.ack_manager.buffer
        found = (buffer.get(message_id), buffer.get_by_idempotency_token(token) if token else None)
        for record in found:
            if (
                record is not None
                and record.direction == "in"
                and record.ack_stage in (C.FULFILLED, C.REJECTED)
            ):
                result = self.ack_manager.send_ack(
                    message_id, record.ack_stage, record.error_code, record.ack_note
                )
                result.success = record.ack_stage == C.FULFILLED
                return result
        return None

    def _process_new(
        self, envelope: Dict[str, Any], message_type: int, message_id: str
    ) -> SendResult:
        # Send RECEIVED ACK immediately, and READ ACK before processing
        self.ack_manager.auto_ack_received(envelope)
        if _is_expired(envelope):
            reason = f"ttl_ms={envelope['ttl_ms']} has passed"
            return self._not_handled(
                self.ack_manager.send_ack(message_id, _ACK_STAGE_FAILED, C.TTL_EXPIRED, reason), reason
            )
        self.ack_manager.auto_ack_read(message_id)

        handler = self._message_handlers.get(message_type, self._default_handler)
        if handler is None:
            reason = f"No handler for message type {message_type}"
            return self._not_handled(
                self.ack_manager.auto_ack_rejected(message_id, reason, C.UNSUPPORTED_MESSAGE_TYPE),
                reason,
            )
        try:
            handler(envelope)
        except Exception as e:
            logger.exception("Handler failed for message %s", message_id)
            return self._not_handled(
                self.ack_manager.auto_ack_failed(message_id, e), f"{type(e).__name__}: {e}"
            )
        name = getattr(handler, "__name__", type(handler).__name__)
        return self.ack_manager.auto_ack_fulfilled(message_id, f"Processed by {name}")

    @staticmethod
    def _not_handled(result: SendResult, reason: str) -> SendResult:
        result.success = False
        result.reason = f"{reason}; {result.reason}" if result.reason else reason
        return result
