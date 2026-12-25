from __future__ import annotations

import json
import threading
import os
import base64
from abc import ABC, abstractmethod
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Dict, List, Optional, Any, Protocol

from sw4rm._activity_journal import ActivityJournal, new_generation
from sw4rm._files import replace_file
from sw4rm.exceptions import SW4RMError


class ActivityBufferLoadError(SW4RMError):
    """Raised when activity-buffer persistence exists but cannot be loaded.

    A corrupted persistence file previously failed silently and reset the
    buffer to empty, erasing the recovery story. Callers now decide the
    policy (fail closed by default, or catch and degrade explicitly).
    """


_BYTE_FIELDS = ("payload", "audit_proof")
_BYTE_FIELDS_MARKER = "_bytes_fields"


def _encode_envelope(envelope: Any) -> Any:
    """Encode the byte fields in an envelope for JSON storage.

    The marker is deliberately part of the snapshot representation so an
    ordinary string payload remains a string when loaded.  ``payload`` and
    ``audit_proof`` are the protocol's canonical byte fields; other envelope
    values are left untouched.
    """
    if not isinstance(envelope, dict):
        return envelope

    encoded = envelope.copy()
    byte_fields = []
    for field_name in _BYTE_FIELDS:
        value = encoded.get(field_name)
        if isinstance(value, bytes):
            encoded[field_name] = base64.b64encode(value).decode("ascii")
            byte_fields.append(field_name)
    if byte_fields:
        encoded[_BYTE_FIELDS_MARKER] = byte_fields
    return encoded


def _decode_envelope(envelope: Any) -> Any:
    """Decode current and legacy base64 envelope byte fields.

    Older JSON snapshots used ``_payload_is_b64``.  Accept that marker while
    writing the shared ``_bytes_fields`` representation for both JSON and
    SQLite.  Invalid marked data is corruption and must fail loudly.
    """
    if not isinstance(envelope, dict):
        raise ValueError("envelope must be an object")

    decoded = envelope.copy()
    marked = decoded.pop(_BYTE_FIELDS_MARKER, [])
    if not isinstance(marked, list) or any(
        not isinstance(field_name, str) or field_name not in _BYTE_FIELDS
        for field_name in marked
    ):
        raise ValueError("invalid envelope byte-field marker")

    marked = list(marked)
    for field_name in _BYTE_FIELDS:
        legacy_marker = decoded.pop(f"_{field_name}_is_b64", False)
        if not isinstance(legacy_marker, bool):
            raise ValueError("invalid legacy byte-field marker")
        if legacy_marker:
            marked.append(field_name)

    for field_name in dict.fromkeys(marked):
        value = decoded.get(field_name)
        if not isinstance(value, str):
            raise ValueError(f"encoded envelope field {field_name!r} must be a string")
        try:
            decoded[field_name] = base64.b64decode(value, validate=True)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"invalid base64 in envelope field {field_name!r}") from exc
    return decoded


def _encode_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """Return ``record`` as it is stored in JSON."""
    return {**record, "envelope": _encode_envelope(record["envelope"])}


def _decode_record(record: Any) -> Dict[str, Any]:
    """Validate one stored record and restore its byte fields."""
    if not isinstance(record, dict):
        raise ValueError("activity record must be an object")
    if not {"message_id", "direction", "envelope"}.issubset(record):
        raise ValueError(f"record {record.get('message_id')!r} is missing required fields")
    if not isinstance(record["message_id"], str):
        raise ValueError("record message_id must be a string")
    return {**record, "envelope": _decode_envelope(record["envelope"])}


def _validated_snapshot(data: Any) -> tuple[Dict[str, Dict[str, Any]], List[str]]:
    """Validate and decode an activity-buffer snapshot without dropping data."""
    if not isinstance(data, dict):
        raise ValueError("snapshot must be an object")
    if "records" not in data or "order" not in data:
        raise ValueError("snapshot requires records and order")

    records = data["records"]
    order = data["order"]
    if not isinstance(records, dict):
        raise ValueError("snapshot records must be an object")
    if not isinstance(order, list) or any(not isinstance(mid, str) for mid in order):
        raise ValueError("snapshot order must be a list of message IDs")
    if len(order) != len(set(order)):
        raise ValueError("snapshot order contains duplicate message IDs")

    decoded_records: Dict[str, Dict[str, Any]] = {}
    for message_id, record in records.items():
        if not isinstance(message_id, str):
            raise ValueError("snapshot records must map string IDs to objects")
        decoded = _decode_record(record)
        if decoded["message_id"] != message_id:
            raise ValueError(f"record key {message_id!r} does not match message_id")
        decoded_records[message_id] = decoded

    if set(order) != set(decoded_records):
        raise ValueError("snapshot order and records contain different message IDs")
    return decoded_records, order


class PersistenceBackend(Protocol):
    """Interface for activity buffer persistence backends.

    A backend can also define
    ``save_changes(changed: List[Dict[str, Any]], removed: List[str]) -> bool``
    to store only what changed since the last save. ``removed`` applies first.
    A changed record keeps its place in the order unless it was also removed; a
    new one goes last. Returning False, or not defining the method, makes the
    buffer call ``save_records`` with everything instead.
    """

    def save_records(self, records: Dict[str, Dict[str, Any]], order: List[str]) -> None:
        """Save activity records and their ordering."""
        ...

    def load_records(self) -> tuple[Dict[str, Dict[str, Any]], List[str]]:
        """Load activity records and their ordering. Returns (records, order)."""
        ...

    def clear(self) -> None:
        """Clear all stored data."""
        ...


class JSONFilePersistence:
    """JSON file-based persistence for activity buffer.

    ``file_path`` holds a full snapshot. Later changes are added to
    ``<file_path>.journal``, so saving an ACK writes one record rather than all
    of them. Once that log is as large as the snapshot, the next save writes a
    new snapshot. Move or copy the two files together.
    """

    def __init__(self, file_path: str = "sw4rm_activity.json"):
        self.file_path = Path(file_path)
        self._journal = ActivityJournal(Path(f"{self.file_path}.journal"))

    def save_records(self, records: Dict[str, Dict[str, Any]], order: List[str]) -> None:
        """Save records to JSON file with fsync-durable atomic write."""
        generation = new_generation()
        data = {
            "records": {mid: _encode_record(record) for mid, record in records.items()},
            "order": order,
            "version": "1.0",
            "generation": generation,
        }
        _validated_snapshot(data)
        text = json.dumps(data, indent=2)

        self._journal.stop()
        replace_file(self.file_path.with_suffix('.tmp'), self.file_path, text)
        self._journal.clear()
        self._journal.start(generation, len(text))

    def save_changes(self, changed: List[Dict[str, Any]], removed: List[str]) -> bool:
        """Durably log the changes. Returns False if a full save is due."""
        put = [_encode_record(record) for record in changed]
        for record in put:
            _decode_record(record)
        if not self.file_path.exists():
            return False
        return self._journal.append({"remove": removed, "put": put})

    def load_records(self) -> tuple[Dict[str, Dict[str, Any]], List[str]]:
        """Load records from JSON file.

        Returns ({}, []) when the file does not exist (fresh start).
        Raises ActivityBufferLoadError on corruption — callers decide the
        failure policy; silent reset hides data loss.
        """
        if not self.file_path.exists():
            return {}, []

        try:
            text = self.file_path.read_text(encoding="utf-8")
            data = json.loads(text)
            records, order = _validated_snapshot(data)
            ordered = {message_id: records[message_id] for message_id in order}
            for entry in self._journal.replay(data.get("generation"), len(text)):
                for message_id in entry["remove"]:
                    ordered.pop(message_id, None)
                for stored in entry["put"]:
                    record = _decode_record(stored)
                    ordered[record["message_id"]] = record
            return ordered, list(ordered)
        except (ValueError, TypeError, KeyError, OSError) as e:
            self._journal.stop()
            raise ActivityBufferLoadError(
                f"Activity buffer persistence file is corrupted: {self.file_path}: {e}"
            ) from e

    def clear(self) -> None:
        """Remove the snapshot, then the log that extends it."""
        self.file_path.unlink(missing_ok=True)
        self._journal.clear()


@dataclass
class PersistentActivityRecord:
    """Serializable activity record."""
    message_id: str
    direction: str
    envelope: Dict[str, Any]
    ts_ms: int = field(default_factory=lambda: int(__import__('time').time() * 1000))
    ack_stage: int = 0
    error_code: int = 0
    ack_note: str = ""

    def ack(self, stage: int, error_code: int = 0, note: str = "") -> None:
        """Update ACK information."""
        self.ack_stage = stage
        self.error_code = error_code
        self.ack_note = note

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for serialization."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> PersistentActivityRecord:
        """Create from dictionary."""
        return cls(**data)


class SQLitePersistence:
    """SQLite-backed persistence for activity buffer.

    Stores one row per activity record, preserving insertion order via an
    auto-increment sequence. Saving changes touches only the changed rows.

    Schema:
      activity_records(
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        message_id TEXT UNIQUE NOT NULL,
        ts_ms INTEGER NOT NULL,
        direction TEXT NOT NULL,
        envelope_json TEXT NOT NULL,
        ack_stage INTEGER NOT NULL,
        error_code INTEGER NOT NULL,
        ack_note TEXT NOT NULL
      )
    """

    def __init__(self, db_path: str = "sw4rm_activity.sqlite3") -> None:
        self.db_path = db_path
        # Opening and closing the database costs more disk syncs than a commit,
        # so saves share one connection.
        self._writer = None
        self._writer_lock = threading.Lock()
        self._ensure_db()

    def close(self) -> None:
        """Close the connection that saves use. The next save opens a new one."""
        with self._writer_lock:
            writer, self._writer = self._writer, None
        if writer is not None:
            writer.close()

    def _connect(self):
        import sqlite3  # Local import to avoid hard dependency where unavailable
        con = sqlite3.connect(self.db_path, check_same_thread=False)
        # Safer defaults for durability and responsiveness in low-throughput use
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("PRAGMA synchronous=FULL;")
        con.execute("PRAGMA foreign_keys=ON;")
        con.execute("PRAGMA busy_timeout=5000;")
        return con

    def _ensure_db(self) -> None:
        con = self._connect()
        try:
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS activity_records (
                  seq INTEGER PRIMARY KEY AUTOINCREMENT,
                  message_id TEXT UNIQUE NOT NULL,
                  ts_ms INTEGER NOT NULL,
                  direction TEXT NOT NULL,
                  envelope_json TEXT NOT NULL,
                  ack_stage INTEGER NOT NULL,
                  error_code INTEGER NOT NULL,
                  ack_note TEXT NOT NULL
                );
                """
            )
            con.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_activity_message_id ON activity_records(message_id);"
            )
            con.commit()
        finally:
            con.close()

    def save_records(self, records: Dict[str, Dict[str, Any]], order: List[str]) -> None:
        """Replace everything stored with ``records``, inserted in ``order``."""
        encoded_records = {mid: _encode_record(record) for mid, record in records.items()}
        _validated_snapshot({"records": encoded_records, "order": order})
        self._write("DELETE FROM activity_records;", [()], [encoded_records[mid] for mid in order])

    def save_changes(self, changed: List[Dict[str, Any]], removed: List[str]) -> bool:
        """Store only the changed and removed rows, in one transaction."""
        encoded = [_encode_record(record) for record in changed]
        for record in encoded:
            _decode_record(record)
        self._write(
            "DELETE FROM activity_records WHERE message_id = ?;",
            [(message_id,) for message_id in removed],
            encoded,
        )
        return True

    def _write(self, delete: str, delete_rows: List[tuple], encoded: List[Dict[str, Any]]) -> None:
        """Run ``delete`` for each row, then insert or update ``encoded`` records."""
        with self._writer_lock:
            if self._writer is None:
                self._writer = self._connect()
            con = self._writer
            with con:  # commits, or rolls back if anything below fails
                cur = con.cursor()
                cur.execute("BEGIN IMMEDIATE;")
                cur.executemany(delete, delete_rows)
                cur.executemany(
                    """
                    INSERT INTO activity_records (
                        message_id, ts_ms, direction, envelope_json,
                        ack_stage, error_code, ack_note
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(message_id) DO UPDATE SET
                        ts_ms = excluded.ts_ms,
                        direction = excluded.direction,
                        envelope_json = excluded.envelope_json,
                        ack_stage = excluded.ack_stage,
                        error_code = excluded.error_code,
                        ack_note = excluded.ack_note;
                    """,
                    [
                        (
                            str(rec["message_id"]),
                            int(rec.get("ts_ms", 0)),
                            str(rec["direction"]),
                            json.dumps(rec["envelope"]),
                            int(rec.get("ack_stage", 0)),
                            int(rec.get("error_code", 0)),
                            str(rec.get("ack_note", "")),
                        )
                        for rec in encoded
                    ],
                )

    def load_records(self) -> tuple[Dict[str, Dict[str, Any]], List[str]]:
        """Load records ordered by insertion sequence."""
        con = self._connect()
        try:
            cur = con.cursor()
            cur.execute(
                "SELECT message_id, ts_ms, direction, envelope_json, ack_stage, error_code, ack_note\n                 FROM activity_records ORDER BY seq ASC;"
            )
            rows = cur.fetchall()
        finally:
            con.close()

        records: Dict[str, Dict[str, Any]] = {}
        order: List[str] = []
        for (mid, ts_ms, direction, envelope_json, ack_stage, error_code, ack_note) in rows:
            try:
                envelope = _decode_envelope(json.loads(envelope_json))
            except (ValueError, TypeError) as exc:
                raise ActivityBufferLoadError(
                    f"Activity buffer SQLite record {mid!r} is corrupted: {exc}"
                ) from exc
            data = {
                "message_id": mid,
                "ts_ms": int(ts_ms),
                "direction": direction,
                "envelope": envelope,
                "ack_stage": int(ack_stage),
                "error_code": int(error_code),
                "ack_note": ack_note,
            }
            records[mid] = data
            order.append(mid)
        return records, order

    def clear(self) -> None:
        con = self._connect()
        try:
            con.execute("DELETE FROM activity_records;")
            con.commit()
        finally:
            con.close()
