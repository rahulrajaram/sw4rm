from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, Optional, Callable, List
from dataclasses import dataclass

from .clients.router import RouterClient
from .activity_buffer import FINISHED_ACK_STAGES, PersistentActivityBuffer
from .exceptions import BufferFullError
from .persistence import PersistentActivityRecord
from .acks import build_ack_envelope
from .error_mapping import ErrorCodeMapper, DEFAULT_MAPPER
from . import constants as C

logger = logging.getLogger(__name__)


@dataclass
class SendResult:
    """Result of sending a message with ACK tracking."""
    success: bool
    message_id: str
    accepted: bool
    reason: str = ""
    activity_record: Optional[PersistentActivityRecord] = None


class ACKLifecycleManager:
    """Manages ACK lifecycle integration with router responses and activity buffer.

    The manager turns on ``evict_finished`` for its buffer: every handled message
    adds several records, so a full buffer must be able to drop finished ones.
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

    def send_message_with_ack(self, envelope: Dict[str, Any]) -> SendResult:
        """Send a message and automatically handle ACK lifecycle."""
        return self._send_tracked(envelope)

    def _send_tracked(
        self, envelope: Dict[str, Any], received_update: Optional[Dict[str, Any]] = None
    ) -> SendResult:
        """Send and track an envelope.

        ``received_update`` marks the envelope as our ACK for a received message
        and holds the update for that message's own record. Such an ACK is sent
        even if the buffer has no room to track it.
        """
        message_id = envelope.get("message_id", "")
        activity_record = None

        try:
            try:
                activity_record = self.buffer.record_outgoing(envelope)
            except BufferFullError as e:
                if received_update is None:
                    raise
                logger.warning("Sending ACK %s untracked: %s", message_id, e)

            # Send to router
            response = self.router.send_message(envelope)

            # Process router response
            accepted = getattr(response, 'accepted', False)
            reason = getattr(response, 'reason', '')

            # Generate automatic ACK based on router response
            if self.auto_ack and activity_record:
                ack_stage = C.FULFILLED if accepted else C.REJECTED
                error_code = C.ERROR_CODE_UNSPECIFIED if accepted else C.VALIDATION_ERROR
                self._ack_record(activity_record, ack_stage, error_code, reason)

            if received_update is not None:
                self._update_received(received_update, accepted, reason)
            if self.auto_ack or received_update is not None:
                self.buffer.flush()

            return SendResult(
                success=True,
                message_id=message_id,
                accepted=accepted,
                reason=reason,
                activity_record=activity_record
            )

        except Exception as e:
            # Handle send failure using configurable error mapper
            error_code = self.error_mapper.map_exception(e)

            if activity_record:
                self._ack_record(activity_record, C.FAILED, error_code, str(e))
            if received_update is not None:
                self._update_received(received_update, False, str(e))
            if activity_record or received_update is not None:
                self.buffer.flush()

            return SendResult(
                success=False,
                message_id=message_id,
                accepted=False,
                reason=str(e),
                activity_record=activity_record
            )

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
        """Process an incoming ACK message and update activity records."""
        try:
            # Parse ACK from envelope payload
            if envelope.get("message_type") != C.ACKNOWLEDGEMENT:
                return None

            payload = envelope.get("payload", b"")
            if isinstance(payload, bytes):
                ack_data = json.loads(payload.decode('utf-8'))
            else:
                ack_data = payload

            # Update activity buffer
            updated_record = self.buffer.ack(ack_data)
            if updated_record:
                self.buffer.flush()
            
            return updated_record

        except (json.JSONDecodeError, KeyError) as e:
            print(f"[ACK] Failed to process incoming ACK: {e}")
            return None

    def send_ack(self, ack_for_message_id: str, stage: int, error_code: int = C.ERROR_CODE_UNSPECIFIED, note: str = "") -> SendResult:
        """Send an ACK message for a received message.

        The received message's own record moves to ``stage`` once the router
        accepts the ACK. A final stage is recorded either way, with a note if
        the ACK was not accepted; check the result to retry it.
        """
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
        """Find messages that may need retry or follow-up ACKs."""
        now = int(time.time() * 1000)
        timeout_ms = self.ack_timeout_seconds * 1000
        
        stale_records = []
        for record in self.buffer.unacked():
            age_ms = now - record.ts_ms
            if age_ms > timeout_ms:
                stale_records.append(record)
        
        return stale_records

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
        return self.send_ack(message_id, C.FAILED, error_code=error_code, note=str(error))


class MessageProcessor:
    """High-level message processor with automatic ACK handling."""

    def __init__(self, ack_manager: ACKLifecycleManager):
        self.ack_manager = ack_manager
        self._message_handlers: Dict[int, Callable[[Dict[str, Any]], Any]] = {}
        self._default_handler: Optional[Callable[[Dict[str, Any]], Any]] = None

    def register_handler(self, message_type: int, handler: Callable[[Dict[str, Any]], Any]) -> None:
        """Register a handler for a specific message type."""
        self._message_handlers[message_type] = handler

    def set_default_handler(self, handler: Callable[[Dict[str, Any]], Any]) -> None:
        """Set a default handler for unregistered message types."""
        self._default_handler = handler

    def process_message(self, envelope: Dict[str, Any]) -> SendResult:
        """Process an incoming message with automatic ACK handling."""
        message_type = envelope.get("message_type", C.MESSAGE_TYPE_UNSPECIFIED)
        message_id = envelope.get("message_id", "")

        # Never answer an ACK with an ACK, even a malformed one: two agents
        # would keep acknowledging each other forever.
        if message_type == C.ACKNOWLEDGEMENT:
            try:
                self.ack_manager.process_incoming_ack(envelope)
            except Exception as e:
                logger.warning("Ignoring unusable ACK %s: %s", message_id, e)
                return SendResult(success=False, message_id=message_id, accepted=False, reason=str(e))
            return SendResult(success=True, message_id=message_id, accepted=True, reason="ACK processed")

        try:
            # Send RECEIVED ACK immediately
            self.ack_manager.auto_ack_received(envelope)

            # Send READ ACK before processing
            self.ack_manager.auto_ack_read(message_id)

            # Find and execute handler
            handler = self._message_handlers.get(message_type, self._default_handler)
            
            if handler:
                result = handler(envelope)
                # Send FULFILLED ACK on successful processing
                return self.ack_manager.auto_ack_fulfilled(message_id, f"Processed by {handler.__name__}")
            else:
                # No handler available - reject
                return self.ack_manager.auto_ack_rejected(
                    message_id, 
                    f"No handler for message type {message_type}",
                    C.UNSUPPORTED_MESSAGE_TYPE
                )

        except Exception as e:
            # Send FAILED ACK on processing error
            return self.ack_manager.auto_ack_failed(message_id, e)
