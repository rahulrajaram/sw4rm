from __future__ import annotations

import errno
import json
import threading
import os
import base64
from abc import ABC, abstractmethod
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Dict, List, Optional, Any, Protocol

from sw4rm._activity_journal import ActivityJournal, new_generation
from sw4rm._file_owner import FileOwner
from sw4rm._files import replace_file, set_aside
from sw4rm.exceptions import SW4RMError


class ActivityBufferLoadError(SW4RMError):
    """Raised when saved activity is damaged or malformed.

    Problems reaching it, such as missing permissions or a locked database,
    keep their own exception, because the saved records may still be good.

    A corrupted persistence file previously failed silently and reset the
    buffer to empty, erasing the recovery story. Callers now decide the
    policy (fail closed by default, or catch and degrade explicitly).
    """


def _file_state(stat: os.stat_result) -> tuple[int, ...]:
    """Values that change when a file is replaced or edited."""
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


_BYTE_FIELDS = ("payload", "audit_proof")
_BYTE_FIELDS_MARKER = "_bytes_fields"


_RECORD_TYPES = {
    "direction": str,
    "ts_ms": int,
    "ack_stage": int,
    "error_code": int,
    "ack_note": str,
}


def _encode_envelope(envelope: Any) -> Any:
    """Encode the byte fields in an envelope for JSON storage.

    The marker is deliberately part of the snapshot representation so an
    ordinary string payload remains a string when loaded.  ``payload`` and
    ``audit_proof`` are the protocol's canonical byte fields. A protobuf
    ``timestamp``, as in a received envelope, is stored in the form that
    ``build_envelope`` gives it. Other values are left untouched.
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
    timestamp = encoded.get("timestamp")
    if hasattr(timestamp, "seconds") and hasattr(timestamp, "nanos"):
        encoded["timestamp"] = {"seconds": timestamp.seconds, "nanos": timestamp.nanos}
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
    for name, kind in _RECORD_TYPES.items():
        value = record.get(name, kind())
        if not isinstance(value, kind) or isinstance(value, bool):
            raise ValueError(f"record field {name!r} must be {kind.__name__}")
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

    ``load_records`` raises ``ActivityBufferLoadError`` if what is stored is
    damaged. ``save_records`` must then still work, and replace it. The backends
    in this module keep the damaged files under a name with ``.damaged-`` in it.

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
        self._snapshot: Optional[tuple[int, ...]] = None  # the file the log extends
        self._owner = FileOwner(self.file_path)
        self._was_missing = False  # when the records were loaded

    def save_records(self, records: Dict[str, Dict[str, Any]], order: List[str]) -> None:
        """Save records to JSON file with fsync-durable atomic write."""
        self._owner.claim()
        if self._was_missing and self._snapshot is None and self.file_path.exists():
            raise FileExistsError(
                errno.EEXIST, "Created by something else after this buffer started", str(self.file_path)
            )
        generation = new_generation()
        data = {
            "records": {mid: _encode_record(record) for mid, record in records.items()},
            "order": order,
            "version": "1.0",
            "generation": generation,
            "follows": self._journal.generation_on_disk(),
        }
        _validated_snapshot(data)
        text = json.dumps(data, indent=2)

        self._journal.stop()
        replace_file(self.file_path, text, prepare=self._owner.claim_new)
        self._snapshot = _file_state(self.file_path.stat())
        self._journal.clear()
        self._journal.start(generation, len(text))

    def save_changes(self, changed: List[Dict[str, Any]], removed: List[str]) -> bool:
        """Durably log the changes. Returns False if a full save is due."""
        put = [_encode_record(record) for record in changed]
        for record in put:
            _decode_record(record)
        self._owner.claim()  # A forked child does not have the parent's claim.
        try:
            if _file_state(self.file_path.stat()) != self._snapshot:
                return False  # Loading would ignore a log that extends another file.
        except FileNotFoundError:
            return False
        return self._journal.append({"remove": removed, "put": put})

    def load_records(self) -> tuple[Dict[str, Dict[str, Any]], List[str]]:
        """Load records from JSON file.

        Returns ({}, []) when the file does not exist (fresh start).
        Raises ActivityBufferLoadError on corruption — callers decide the
        failure policy; silent reset hides data loss. A file that cannot be
        read raises its own OSError.
        """
        self._journal.stop()
        self._owner.claim()
        self._snapshot = None
        self._was_missing = False
        try:
            with open(self.file_path, "rb") as file:
                self._snapshot = _file_state(os.fstat(file.fileno()))
                raw = file.read()
        except FileNotFoundError:
            self._was_missing = True
            raw = None

        try:
            if raw is None:
                self._journal.replay(None, None, 0)  # must not hold any changes
                return {}, []
            text = raw.decode("utf-8")
            data = json.loads(text)
            if isinstance(data, dict) and data.get("version", "1.0") != "1.0":
                raise ValueError(
                    f"it has version {data['version']!r}, but this SDK reads only '1.0'. "
                    "A newer SDK may have written it"
                )
            records, order = _validated_snapshot(data)
            ordered = {message_id: records[message_id] for message_id in order}
            for entry in self._journal.replay(
                data.get("generation"),
                data.get("follows"),
                len(text),
                # JavaScript and Rust store a generation, but not the one before.
                names_previous="follows" in data or "generation" not in data,
            ):
                for message_id in entry["remove"]:
                    ordered.pop(message_id, None)
                for stored in entry["put"]:
                    record = _decode_record(stored)
                    ordered[record["message_id"]] = record
            return ordered, list(ordered)
        except (ValueError, TypeError, KeyError) as e:
            self._journal.stop()
            raise ActivityBufferLoadError(
                f"Activity buffer persistence file is corrupted: {self.file_path}: {e}"
            ) from e

    def clear(self) -> None:
        """Remove the snapshot and its log."""
        # Either file alone could bring old records back or look like damage.
        self.save_records({}, [])
        self.file_path.unlink(missing_ok=True)
        self._journal.stop()
        self._snapshot = None
        self._was_missing = True

    def _set_aside(self) -> Path:
        """Keep the damaged files under another name, which is returned."""
        self._journal.stop()
        return set_aside(self.file_path, [".journal"])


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


def _rows(encoded: List[Dict[str, Any]]) -> List[tuple]:
    """Turn encoded records into rows for ``activity_records``."""
    return [
        (
            rec["message_id"],
            rec.get("ts_ms", 0),
            rec["direction"],
            json.dumps(rec["envelope"]),
            rec.get("ack_stage", 0),
            rec.get("error_code", 0),
            rec.get("ack_note", ""),
        )
        for rec in encoded
    ]


def _is_damage(exc: BaseException) -> bool:
    """Whether a database error is about the file's contents.

    Python raises plain DatabaseError for a damaged file, and OperationalError
    for locks, permissions, disk errors and a table with the wrong columns.
    """
    import sqlite3

    return type(exc) is sqlite3.DatabaseError or (
        isinstance(exc, sqlite3.OperationalError)
        and ("no such column" in str(exc) or "has no column" in str(exc))
    )


class SQLitePersistence:
    """SQLite-backed persistence for activity buffer.

    Stores one row per activity record, preserving insertion order via an
    auto-increment sequence. Saving changes touches only the changed rows.
    A full save starts a new database file if the current one is damaged, or is
    not the one the earlier saves went to.

    One process uses the database at a time. Another one gets a BlockingIOError
    until this object is gone or its process ends. The lock is on the empty file
    ``<db_path>.lock``. New files can be read only by their owner.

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
        # The file that holds everything saved so far, or None if none does.
        self._file: Optional[tuple[int, int]] = None
        self._lock_path = Path(f"{db_path}.lock")
        self._owner = FileOwner(self._lock_path)
        try:
            self._connect().close()
            self._file = self._current_file()
        except Exception as exc:
            if not _is_damage(exc):  # Loading reports damage.
                raise

    def close(self) -> None:
        """Close the connection that saves use. The next save opens a new one."""
        with self._writer_lock:
            self._close_writer()

    def _close_writer(self) -> None:
        writer, self._writer = self._writer, None
        if writer is not None:
            writer.close()

    def _current_file(self) -> Optional[tuple[int, int]]:
        """Identify the file now at ``db_path``, or None if there is none."""
        try:
            stat = os.stat(self.db_path)
        except FileNotFoundError:
            return None
        return (stat.st_dev, stat.st_ino)

    def _connect(self):
        """Open the database, creating it if it does not exist."""
        import sqlite3  # Local import to avoid hard dependency where unavailable
        for path in (self._lock_path, self.db_path):
            try:
                os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            except FileExistsError:
                pass
            if path is self._lock_path:
                self._owner.claim()
        con = sqlite3.connect(self.db_path, check_same_thread=False)
        try:
            version = con.execute("PRAGMA user_version;").fetchone()[0]
            if version != 0:
                raise ActivityBufferLoadError(
                    f"Activity buffer database has version {version}, but this SDK reads only 0. "
                    f"A newer SDK may have written it: {self.db_path}"
                )
            # Safer defaults for durability and responsiveness in low-throughput use
            con.execute("PRAGMA journal_mode=WAL;")
            con.execute("PRAGMA synchronous=FULL;")
            con.execute("PRAGMA foreign_keys=ON;")
            con.execute("PRAGMA busy_timeout=5000;")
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
        except BaseException:
            con.close()
            raise
        return con

    def save_records(self, records: Dict[str, Dict[str, Any]], order: List[str]) -> None:
        """Replace everything stored with ``records``, inserted in ``order``."""
        encoded_records = {mid: _encode_record(record) for mid, record in records.items()}
        _validated_snapshot({"records": encoded_records, "order": order})
        rows = _rows([encoded_records[mid] for mid in order])
        with self._writer_lock:
            if not self._holds_saved_records():
                self._remove_files()
            try:
                self._replace_all(rows)
            except Exception as exc:
                if not _is_damage(exc):
                    raise
                self._remove_files()
                self._replace_all(rows)

    def save_changes(self, changed: List[Dict[str, Any]], removed: List[str]) -> bool:
        """Store only the changed and removed rows, in one transaction.

        Returns False if a full save is due, because the file is damaged or is
        not the one that holds the earlier saves.
        """
        encoded = [_encode_record(record) for record in changed]
        for record in encoded:
            _decode_record(record)
        rows = _rows(encoded)
        with self._writer_lock:
            if not self._holds_saved_records():
                return False
            try:
                self._write(
                    "DELETE FROM activity_records WHERE message_id = ?;",
                    [(message_id,) for message_id in removed],
                    rows,
                )
            except Exception as exc:
                if not _is_damage(exc):
                    raise
                self._file = None
                return False
            # The open connection keeps writing to a file that was moved away.
            return self._holds_saved_records()

    def _holds_saved_records(self) -> bool:
        """Whether ``db_path`` is still the file the earlier saves went to."""
        return self._file is not None and self._file == self._current_file()

    def _remove_files(self) -> None:
        """Delete the database, with the side files that could damage a new one."""
        self._close_writer()
        self._file = None
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(f"{self.db_path}{suffix}").unlink(missing_ok=True)

    def _set_aside(self) -> Path:
        """Keep the damaged files under another name, which is returned."""
        with self._writer_lock:
            self._close_writer()
            self._file = None
            return set_aside(Path(self.db_path), ["-wal", "-shm", "-journal"])

    def _replace_all(self, rows: List[tuple]) -> None:
        if self._writer is None:
            self._writer = self._connect()
        target = self._file or self._current_file()
        self._write("DELETE FROM activity_records;", [()], rows)
        self._file = target
        if not self._holds_saved_records():
            raise OSError(f"{self.db_path} was replaced during a save")

    def _write(self, delete: str, delete_rows: List[tuple], rows: List[tuple]) -> None:
        """Run ``delete`` for each row, then insert or update ``rows``."""
        if self._writer is None:
            self._writer = self._connect()
        with self._writer as con:  # commits, or rolls back if anything below fails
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
                rows,
            )

    def load_records(self) -> tuple[Dict[str, Dict[str, Any]], List[str]]:
        """Load records ordered by insertion sequence.

        Raises ActivityBufferLoadError if the database or a row is damaged.
        Other database errors, such as a lock or a missing permission, are
        raised as they are.
        """
        records: Dict[str, Dict[str, Any]] = {}
        try:
            for mid, ts_ms, direction, envelope_json, ack_stage, error_code, ack_note in self._read_rows():
                records[mid] = _decode_record({
                    "message_id": mid,
                    "ts_ms": ts_ms,
                    "direction": direction,
                    "envelope": json.loads(envelope_json),
                    "ack_stage": ack_stage,
                    "error_code": error_code,
                    "ack_note": ack_note,
                })
        except Exception as exc:
            if not isinstance(exc, (ValueError, TypeError)) and not _is_damage(exc):
                raise
            self._file = None
            raise ActivityBufferLoadError(
                f"Activity buffer database is corrupted: {self.db_path}: {exc}"
            ) from exc
        return records, list(records)

    def _read_rows(self) -> List[tuple]:
        with self._writer_lock:
            con = self._connect()
            try:
                if self._current_file() != self._file:
                    self._close_writer()  # It may have an earlier file open.
                    self._file = self._current_file()
                # Text that is not UTF-8 then raises UnicodeDecodeError.
                con.text_factory = lambda raw: raw.decode("utf-8")
                return con.execute(
                    """
                    SELECT message_id, ts_ms, direction, envelope_json,
                           ack_stage, error_code, ack_note
                    FROM activity_records ORDER BY seq ASC;
                    """
                ).fetchall()
            finally:
                con.close()

    def clear(self) -> None:
        """Remove every record."""
        self.save_records({}, [])
