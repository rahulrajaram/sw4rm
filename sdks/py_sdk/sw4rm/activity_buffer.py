from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, Optional, Any, List, Tuple
from collections import deque

from . import constants as C
from .exceptions import BufferFullError
from .persistence import (
    ActivityBufferLoadError,
    PersistenceBackend,
    JSONFilePersistence,
    PersistentActivityRecord,
)

logger = logging.getLogger(__name__)

# AckStage.FAILED of common.proto. ``constants.FAILED`` is the agent state 10.
_ACK_STAGE_FAILED = 5

#: ACK stages after which a record needs no further ACK activity.
FINISHED_ACK_STAGES = frozenset({C.FULFILLED, C.REJECTED, _ACK_STAGE_FAILED, C.TIMED_OUT})


_ACK_STAGE_NAMES = {
    "ACK_STAGE_UNSPECIFIED": C.ACK_STAGE_UNSPECIFIED,
    "RECEIVED": C.RECEIVED,
    "READ": C.READ,
    "FULFILLED": C.FULFILLED,
    "REJECTED": C.REJECTED,
    "FAILED": _ACK_STAGE_FAILED,
    "TIMED_OUT": C.TIMED_OUT,
}


def _stage_number(stage: Any) -> int:
    """Return the number of an ACK stage given by number or by name.

    ``constants.FAILED`` is 10, an agent state. There is no ACK stage 10, and
    releases up to 0.6.0 sent it for FAILED, so it means that.
    """
    if isinstance(stage, str) and stage in _ACK_STAGE_NAMES:
        return _ACK_STAGE_NAMES[stage]
    number = int(stage)
    return _ACK_STAGE_FAILED if number == C.FAILED else number


def _apply_ack(record: Any, stage: int, error_code: int, note: str) -> bool:
    """Apply an ACK to a record. Returns False if it changes nothing.

    A final stage stays as it is (spec 11.1), and progress never goes back.
    Stage 0 stores only the error code and the note.
    """
    if stage not in _ACK_STAGE_NAMES.values():
        problem = "its stage is unknown"
    elif record.ack_stage in FINISHED_ACK_STAGES:
        problem = f"the message already finished with stage {record.ack_stage}"
    elif C.ACK_STAGE_UNSPECIFIED < stage < record.ack_stage:
        problem = f"the message already reached stage {record.ack_stage}"
    else:
        record.ack(stage=stage or record.ack_stage, error_code=error_code, note=note)
        if stage:
            record.envelope["state"] = stage + 1  # EnvelopeState counts SENT too
        return True
    logger.warning(
        "Ignored an ACK for %s at %d ms because %s: stage=%s error_code=%s note=%r (recorded at %d ms)",
        record.message_id, int(time.time() * 1000), problem, stage, error_code, note, record.ts_ms,
    )
    return False


def _apply_state(record: Any, state: int) -> None:
    """Set the envelope state, and the ACK stage that means the same."""
    record.envelope["state"] = state
    if C.SENT < state <= C.TIMED_OUT_ENVELOPE:
        record.ack_stage = state - 1


def _drop_oldest_finished(
    by_id: Dict[str, Any], order: deque[str], by_token: Dict[str, str]
) -> Optional[str]:
    """Drop the oldest finished record and return its ID, or None if there is none."""
    for index, message_id in enumerate(order):
        record = by_id.get(message_id)
        if record is None or record.ack_stage not in FINISHED_ACK_STAGES:
            continue
        del order[index]
        del by_id[message_id]
        token = record.envelope.get("idempotency_token", "")
        if token and by_token.get(token) == message_id:
            del by_token[token]
        return message_id
    return None


def is_terminal_state(state: int) -> bool:
    """Check if an envelope state is terminal (no further transitions expected).

    Terminal states are: FULFILLED, REJECTED, FAILED, TIMED_OUT

    Args:
        state: Envelope state value

    Returns:
        True if state is terminal, False otherwise
    """
    return state in (
        C.FULFILLED_ENVELOPE,
        C.REJECTED_ENVELOPE,
        C.FAILED_ENVELOPE,
        C.TIMED_OUT_ENVELOPE,
    )


@dataclass
class ActivityRecord:
    message_id: str
    direction: str  # "in" | "out"
    envelope: Dict[str, Any]
    ts_ms: int = field(default_factory=lambda: int(time.time() * 1000))
    ack_stage: int = C.ACK_STAGE_UNSPECIFIED
    error_code: int = C.ERROR_CODE_UNSPECIFIED
    ack_note: str = ""

    def ack(self, stage: int, error_code: int = C.ERROR_CODE_UNSPECIFIED, note: str = "") -> None:
        self.ack_stage = stage
        self.error_code = error_code
        self.ack_note = note

    @property
    def state(self) -> int:
        """Get envelope state from the envelope dict."""
        return self.envelope.get("state", C.ENVELOPE_STATE_UNSPECIFIED)

    @property
    def idempotency_token(self) -> str:
        """Get idempotency token from the envelope dict."""
        return self.envelope.get("idempotency_token", "")

    @property
    def correlation_id(self) -> str:
        """Get correlation ID from the envelope dict."""
        return self.envelope.get("correlation_id", "")


class ActivityBuffer:
    """In-memory activity buffer.

    Capacity is enforced per spec 10.1: registrations beyond max_items are
    rejected with BufferFullError rather than silently evicted. With
    ``evict_finished=True`` the oldest finished records (fulfilled, rejected,
    failed or timed out) are dropped first; unfinished ones never are. Dropping
    a record also forgets its idempotency token, so size the buffer to cover
    the deduplication window.

    Tracks inbound/outbound envelopes by message_id and records ACK progression.
    Supports Three-ID model: deduplication via idempotency_token, workflow linking
    via correlation_id, and per-attempt tracking via message_id.

    Not thread-safe; callers should synchronize if used across threads.
    """

    def __init__(
        self,
        *,
        max_items: int = 10000,
        dedup_window_s: int = 3600,
        evict_finished: bool = False,
    ) -> None:
        self._by_id: Dict[str, ActivityRecord] = {}
        self._by_idempotency_token: Dict[str, str] = {}  # token -> message_id
        self._order: deque[str] = deque()
        self._max_items = max_items
        self.dedup_window_s = dedup_window_s  # Default: 1 hour per spec §11.1
        self.evict_finished = evict_finished

    def _check_capacity(self) -> None:
        """Reject new entries when buffer is full per spec §10.1.

        Raises:
            BufferFullError: When buffer is at capacity
        """
        while (
            self.evict_finished
            and len(self._by_id) >= self._max_items
            and _drop_oldest_finished(self._by_id, self._order, self._by_idempotency_token) is not None
        ):
            pass
        if len(self._by_id) >= self._max_items:
            raise BufferFullError(
                f"Activity buffer is full (max {self._max_items} items)",
                current_size=len(self._by_id),
                max_size=self._max_items,
            )

    def _cleanup_expired_dedup_entries(self) -> None:
        """Remove idempotency tokens for records outside dedup window."""
        now_ms = int(time.time() * 1000)
        window_ms = self.dedup_window_s * 1000

        # Find expired tokens
        expired_tokens = []
        for token, message_id in self._by_idempotency_token.items():
            rec = self._by_id.get(message_id)
            if rec and (now_ms - rec.ts_ms) > window_ms:
                expired_tokens.append(token)

        # Remove expired mappings
        for token in expired_tokens:
            del self._by_idempotency_token[token]

    def record_incoming(self, envelope: Dict[str, Any]) -> ActivityRecord:
        mid = str(envelope.get("message_id"))
        if mid not in self._by_id:
            self._check_capacity()
            self._order.append(mid)
        rec = ActivityRecord(message_id=mid, direction="in", envelope=envelope)
        self._by_id[mid] = rec

        # Track idempotency token for deduplication
        token = rec.idempotency_token
        if token:
            self._by_idempotency_token[token] = mid

        self._cleanup_expired_dedup_entries()
        return rec

    def record_outgoing(self, envelope: Dict[str, Any]) -> ActivityRecord:
        mid = str(envelope.get("message_id"))
        if mid not in self._by_id:
            self._check_capacity()
            self._order.append(mid)
        rec = ActivityRecord(message_id=mid, direction="out", envelope=envelope)
        self._by_id[mid] = rec

        # Track idempotency token for deduplication
        token = rec.idempotency_token
        if token:
            self._by_idempotency_token[token] = mid

        self._cleanup_expired_dedup_entries()
        return rec

    def ack(self, ack: Dict[str, Any]) -> Optional[ActivityRecord]:
        """Apply an ACK. Works as in :class:`PersistentActivityBuffer`."""
        target = str(ack.get("ack_for_message_id"))
        rec = self._by_id.get(target)
        if rec:
            _apply_ack(
                rec,
                _stage_number(ack.get("ack_stage", C.ACK_STAGE_UNSPECIFIED)),
                int(ack.get("error_code", C.ERROR_CODE_UNSPECIFIED)),
                str(ack.get("note", "")),
            )
        return rec

    def get(self, message_id: str) -> Optional[ActivityRecord]:
        return self._by_id.get(message_id)

    def unacked(self) -> List[ActivityRecord]:
        return [r for r in self._by_id.values() if r.ack_stage in (C.ACK_STAGE_UNSPECIFIED, C.RECEIVED, C.READ)]

    def recent(self, n: int = 50) -> List[ActivityRecord]:
        ids = list(self._order)[-n:] if n > 0 else []
        return [self._by_id[i] for i in ids if i in self._by_id]

    def update_state(self, message_id: str, new_state: int) -> Optional[ActivityRecord]:
        """Update the envelope state for a specific message.

        Args:
            message_id: The message_id of the envelope to update
            new_state: New envelope state (see constants.EnvelopeState)

        Returns:
            Updated ActivityRecord if found, None otherwise
        """
        rec = self._by_id.get(message_id)
        if rec:
            _apply_state(rec, new_state)
        return rec

    def get_by_idempotency_token(self, token: str) -> Optional[ActivityRecord]:
        """Get an activity record by its idempotency token.

        Used for deduplication: check if an operation with this token
        has already been processed within the deduplication window.

        Args:
            token: Idempotency token to look up

        Returns:
            ActivityRecord if found and within dedup window, None otherwise

        Example:
            >>> # Check for duplicate before processing
            >>> existing = buffer.get_by_idempotency_token(token)
            >>> if existing and not is_terminal_state(existing.state):
            ...     # Duplicate in progress, reject or return cached result
            ...     return existing
        """
        self._cleanup_expired_dedup_entries()
        message_id = self._by_idempotency_token.get(token)
        if message_id:
            return self._by_id.get(message_id)
        return None


class PersistentActivityBuffer:
    """Activity buffer with persistent storage across restarts.

    Supports multiple persistence backends (JSON file, SQLite, etc.)
    and provides reconciliation on startup to restore previous state.
    Includes Three-ID support for deduplication and workflow tracking.

    A save stores only the records changed since the last one, if the backend
    supports it. Change records through this class: an edit made directly to a
    returned record is not noticed.

    A full buffer rejects new records unless ``evict_finished`` is set, which
    works as described for :class:`ActivityBuffer`. Loading never drops an
    unfinished record: if more are stored than ``max_items``, an evicting buffer
    keeps them all and accepts new records once enough have finished.

    Methods can be called from several threads. Handling messages does not wait
    for a save that is writing to disk.
    """

    def __init__(
        self,
        *,
        max_items: int = 10000,
        persistence: Optional[PersistenceBackend] = None,
        dedup_window_s: int = 3600,
        load_failure_mode: str = "raise",
        evict_finished: bool = False,
    ):
        self._by_id: Dict[str, PersistentActivityRecord] = {}
        self._by_idempotency_token: Dict[str, str] = {}  # token -> message_id
        self._order: deque[str] = deque()
        self._max_items = max_items
        self.evict_finished = evict_finished
        self._persistence = persistence or JSONFilePersistence()
        self.dedup_window_s = dedup_window_s
        # "raise" (default): a corrupted persistence file fails startup loudly.
        # "empty": catch and start empty, logging a degraded-mode warning —
        # opt-in escape hatch for best-effort consumers; never silent.
        if load_failure_mode not in ("raise", "empty"):
            raise ValueError(
                f"load_failure_mode must be 'raise' or 'empty', got {load_failure_mode!r}"
            )
        self.load_failure_mode = load_failure_mode
        # _lock guards the records and what the next save has to store. Every ID
        # in _changed is in _by_id. It is held only for work in memory.
        self._lock = threading.Lock()
        self._changed: Dict[str, None] = {}  # used as an ordered set
        self._removed: Dict[str, None] = {}
        # _save_lock lets one thread at a time use the backend, and guards
        # _save_all. Take it before _lock, never after.
        self._save_lock = threading.Lock()
        self._save_all = False  # The stored state does not match ours.

        # Load existing data on initialization
        self._load_from_persistence()

    def _load_from_persistence(self) -> None:
        """Load activity records from persistent storage.

        A missing persistence file is a fresh start (no error). A corrupted or
        malformed one raises ActivityBufferLoadError by default; with
        load_failure_mode="empty" it logs loudly and starts degraded (never
        silently), and keeps the damaged file under another name. Problems reaching it,
        such as missing permissions, always raise.
        """
        by_id: Dict[str, PersistentActivityRecord] = {}
        by_token: Dict[str, str] = {}
        try:
            records_data, order = self._persistence.load_records()
            try:
                for message_id, data in records_data.items():
                    rec = PersistentActivityRecord.from_dict(data)
                    rec.ack_stage = _stage_number(rec.ack_stage)
                    by_id[message_id] = rec
                    token = rec.envelope.get("idempotency_token", "")
                    if token:
                        by_token[token] = message_id
            except (ValueError, TypeError, AttributeError) as e:
                raise ActivityBufferLoadError(f"Saved activity record is malformed: {e}") from e
        except ActivityBufferLoadError:
            if self.load_failure_mode != "empty":
                raise
            set_aside = getattr(self._persistence, "_set_aside", None)
            logger.exception(
                "[ActivityBuffer] CORRUPTED persistence; starting DEGRADED "
                "with an empty buffer — recovery state was not restored. %s",
                f"The damaged file is now {set_aside()}" if set_aside else "",
            )
            self._save_all = True
            return

        self._by_id = by_id
        self._by_idempotency_token = by_token
        self._order = deque(order)
        while (
            self.evict_finished
            and len(self._by_id) > self._max_items
            and self._drop_oldest_finished()
        ):
            pass
        if len(self._by_id) > self._max_items and not self.evict_finished:
            self._check_capacity()

        print(f"[ActivityBuffer] Loaded {len(self._by_id)} records from persistence")

    def _save_to_persistence(self) -> None:
        """Save current state to persistent storage.

        Durability contract: save failures raise — silently swallowed save
        errors made the crash-recovery claim false.
        """
        with self._save_lock:
            with self._lock:
                if not self._changed and not self._removed and not self._save_all:
                    return
                records = [self._by_id[mid].to_dict() for mid in self._changed]
                changed, removed = self._take_pending()
            try:
                save_changes = getattr(self._persistence, "save_changes", None)
                if self._save_all or save_changes is None or not save_changes(
                    records, list(removed)
                ):
                    with self._lock:
                        everything = {mid: rec.to_dict() for mid, rec in self._by_id.items()}
                        order = list(self._order)
                        # This save also covers what changed in the meantime.
                        self._put_back(changed, removed)
                        changed, removed = self._take_pending()
                    self._persistence.save_records(everything, order)
                    self._save_all = False
            except BaseException:
                with self._lock:
                    self._put_back(changed, removed)
                raise

    def _take_pending(self) -> Tuple[Dict[str, None], Dict[str, None]]:
        """Return what has to be saved, and start collecting anew."""
        pending = self._changed, self._removed
        self._changed, self._removed = {}, {}
        return pending

    def _put_back(self, changed: Dict[str, None], removed: Dict[str, None]) -> None:
        """Merge an unfinished save with everything that happened since.

        A record dropped in the meantime is not a change any more. If it also
        came back, it is new, and its later place in the order counts.
        """
        kept = {
            mid: None for mid in changed if mid in self._by_id and mid not in self._removed
        }
        self._changed = {**kept, **self._changed}
        self._removed = {**removed, **self._removed}

    def _drop_oldest_finished(self) -> bool:
        """Drop the oldest finished record. Returns False if there is none."""
        message_id = _drop_oldest_finished(
            self._by_id, self._order, self._by_idempotency_token
        )
        if message_id is None:
            return False
        self._changed.pop(message_id, None)
        self._removed[message_id] = None
        return True

    def _check_capacity(self) -> None:
        """Reject new entries when buffer is full per spec §10.1.

        Raises:
            BufferFullError: When buffer is at capacity
        """
        while (
            self.evict_finished
            and len(self._by_id) >= self._max_items
            and self._drop_oldest_finished()
        ):
            pass
        if len(self._by_id) >= self._max_items:
            raise BufferFullError(
                f"Activity buffer is full (max {self._max_items} items)",
                current_size=len(self._by_id),
                max_size=self._max_items,
            )

    def _cleanup_expired_dedup_entries(self) -> None:
        """Remove idempotency tokens for records outside dedup window."""
        now_ms = int(time.time() * 1000)
        window_ms = self.dedup_window_s * 1000

        # Find expired tokens
        expired_tokens = []
        for token, message_id in self._by_idempotency_token.items():
            rec = self._by_id.get(message_id)
            if rec and (now_ms - rec.ts_ms) > window_ms:
                expired_tokens.append(token)

        # Remove expired mappings
        for token in expired_tokens:
            del self._by_idempotency_token[token]

    def _record(self, direction: str, envelope: Dict[str, Any]) -> PersistentActivityRecord:
        mid = str(envelope.get("message_id"))
        rec = PersistentActivityRecord(message_id=mid, direction=direction, envelope=envelope)
        with self._lock:
            if mid not in self._by_id:
                self._check_capacity()
                self._order.append(mid)
            self._by_id[mid] = rec
            self._changed[mid] = None

            # Track idempotency token for deduplication
            token = rec.envelope.get("idempotency_token", "")
            if token:
                self._by_idempotency_token[token] = mid

            self._cleanup_expired_dedup_entries()
        return rec

    def record_incoming(self, envelope: Dict[str, Any]) -> PersistentActivityRecord:
        """Record an incoming message envelope."""
        return self._record("in", envelope)

    def record_outgoing(self, envelope: Dict[str, Any]) -> PersistentActivityRecord:
        """Record an outgoing message envelope."""
        return self._record("out", envelope)

    def ack(self, ack: Dict[str, Any]) -> Optional[PersistentActivityRecord]:
        """Process an acknowledgment for a previously recorded message.

        Returns the record if the message is known. An ACK that comes after the
        final one, goes back, or has an unknown stage is logged and changes nothing.
        """
        target = str(ack.get("ack_for_message_id"))
        stage = _stage_number(ack.get("ack_stage", C.ACK_STAGE_UNSPECIFIED))
        error_code = int(ack.get("error_code", C.ERROR_CODE_UNSPECIFIED))
        note = str(ack.get("note", ""))
        with self._lock:
            rec = self._by_id.get(target)
            if rec and _apply_ack(rec, stage, error_code, note):
                self._changed[target] = None
        return rec

    def get(self, message_id: str) -> Optional[PersistentActivityRecord]:
        """Get an activity record by message ID."""
        with self._lock:
            return self._by_id.get(message_id)

    def unacked(self) -> List[PersistentActivityRecord]:
        """Get all records that haven't been fully acknowledged."""
        with self._lock:
            return [r for r in self._by_id.values()
                    if r.ack_stage in (C.ACK_STAGE_UNSPECIFIED, C.RECEIVED, C.READ)]

    def recent(self, n: int = 50) -> List[PersistentActivityRecord]:
        """Get the N most recent activity records."""
        with self._lock:
            ids = list(self._order)[-n:] if n > 0 else []
            return [self._by_id[i] for i in ids if i in self._by_id]

    def flush(self) -> None:
        """Save every change so far. Returns once the backend has stored it."""
        self._save_to_persistence()

    def reconcile(self) -> List[PersistentActivityRecord]:
        """Return unacked outgoing messages that may need retry/reconciliation."""
        unacked_outgoing = [
            rec for rec in self.unacked()
            if rec.direction == "out"
        ]
        return unacked_outgoing

    def update_state(self, message_id: str, new_state: int) -> Optional[PersistentActivityRecord]:
        """Update the envelope state for a specific message.

        Args:
            message_id: The message_id of the envelope to update
            new_state: New envelope state (see constants.EnvelopeState)

        Returns:
            Updated PersistentActivityRecord if found, None otherwise
        """
        with self._lock:
            rec = self._by_id.get(message_id)
            if rec:
                _apply_state(rec, new_state)
                self._changed[message_id] = None
        return rec

    def get_by_idempotency_token(self, token: str) -> Optional[PersistentActivityRecord]:
        """Get an activity record by its idempotency token.

        Used for deduplication: check if an operation with this token
        has already been processed within the deduplication window.

        Args:
            token: Idempotency token to look up

        Returns:
            PersistentActivityRecord if found and within dedup window, None otherwise
        """
        with self._lock:
            self._cleanup_expired_dedup_entries()
            message_id = self._by_idempotency_token.get(token)
            if message_id:
                return self._by_id.get(message_id)
        return None

    def clear(self) -> None:
        """Clear all activity records and persistent storage."""
        with self._save_lock:
            with self._lock:
                self._by_id.clear()
                self._by_idempotency_token.clear()
                self._order.clear()
                self._changed.clear()
                self._removed.clear()
            self._save_all = True  # until the backend has cleared its state too
            self._persistence.clear()
            self._save_all = False

    def __enter__(self):
        """Context manager entry."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit - ensure data is saved."""
        self._save_to_persistence()

