"""What a save may miss: other threads, damaged stores and swapped files."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path

import pytest

from sw4rm import constants as C
from sw4rm.activity_buffer import PersistentActivityBuffer
from sw4rm.persistence import ActivityBufferLoadError, JSONFilePersistence, SQLitePersistence


@pytest.fixture(params=[JSONFilePersistence, SQLitePersistence])
def backend(request):
    return request.param


def _open(backend, path: Path, **options) -> PersistentActivityBuffer:
    return PersistentActivityBuffer(persistence=backend(str(path)), **options)


def _ids(buffer) -> list[str]:
    return [record.message_id for record in buffer.recent(1000)]


def _record(buffer, *ids: str) -> None:
    for message_id in ids:
        buffer.record_incoming({"message_id": message_id})


def _finish(buffer, message_id: str) -> None:
    buffer.ack({"ack_for_message_id": message_id, "ack_stage": C.FULFILLED})


class Interrupted:
    """A backend that runs ``during`` in the middle of its next write."""

    def __init__(self, inner, *, fail: bool) -> None:
        self.inner, self.fail, self.during = inner, fail, None
        self.load_records, self.clear = inner.load_records, inner.clear

    def _interrupt(self) -> None:
        during, self.during = self.during, None
        if during is None:
            return
        # A deadlock must fail the test, not hang it.
        thread = threading.Thread(target=during, daemon=True)
        thread.start()
        thread.join(timeout=10)
        assert not thread.is_alive(), "message handling waited for the disk"
        if self.fail:
            raise OSError("disk full")

    def save_changes(self, changed, removed):
        self._interrupt()
        return self.inner.save_changes(changed, removed)

    def save_records(self, records, order):
        self._interrupt()
        self.inner.save_records(records, order)


@pytest.mark.parametrize("fail", [True, False])
@pytest.mark.parametrize("full_save", [True, False])
def test_changes_during_a_save_are_not_lost(backend, tmp_path: Path, fail, full_save) -> None:
    path = tmp_path / "activity"
    store = Interrupted(backend(str(path)), fail=fail)
    if full_save:
        store = _WithoutChanges(store)
    buffer = PersistentActivityBuffer(persistence=store, max_items=3, evict_finished=True)
    _record(buffer, "a", "b", "c")
    buffer.flush()
    _finish(buffer, "a")
    _finish(buffer, "b")

    def meanwhile() -> None:
        _record(buffer, "d", "e")  # drops a and b, which are being saved
        _finish(buffer, "c")
        _record(buffer, "a")  # drops c; a is back, now last

    store.during = meanwhile
    if fail:
        with pytest.raises(OSError):
            buffer.flush()
    else:
        buffer.flush()
    buffer.flush()
    restored = _open(backend, path)
    assert _ids(restored) == _ids(buffer) == ["d", "e", "a"]
    assert [r.to_dict() for r in restored.recent()] == [r.to_dict() for r in buffer.recent()]


class _WithoutChanges:
    """Hides ``save_changes``, so that every save is a full one."""

    def __init__(self, store: Interrupted) -> None:
        object.__setattr__(self, "_store", store)

    def __getattr__(self, name):
        if name == "save_changes":
            raise AttributeError(name)
        return getattr(self._store, name)

    def __setattr__(self, name, value) -> None:
        setattr(self._store, name, value)


def test_threads_can_share_a_buffer(tmp_path: Path) -> None:
    path = tmp_path / "activity"
    buffer = _open(SQLitePersistence, path, max_items=20, evict_finished=True)
    errors = []

    def work(name: str) -> None:
        try:
            for i in range(60):
                _record(buffer, f"{name}{i}")
                buffer.unacked()
                _finish(buffer, f"{name}{i}")
                if i % 5 == 0:
                    buffer.flush()
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=work, args=(name,)) for name in "abcd"]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    buffer.flush()
    assert errors == []
    assert _ids(_open(SQLitePersistence, path)) == _ids(buffer)


def _edit_json(**fields):
    def edit(path: Path) -> None:
        data = json.loads(path.read_text())
        data["records"]["m1"].update(fields)
        path.write_text(json.dumps(data))

    return edit


def _sql(*statements: str):
    def edit(path: Path) -> None:
        connection = sqlite3.connect(path)
        for statement in statements:
            connection.execute(statement)
        connection.commit()
        connection.close()

    return edit


def _overwrite(path: Path) -> None:
    path.write_bytes(b"not a store" * 1000)


def _damage_page(path: Path) -> None:
    with open(path, "r+b") as file:
        file.seek(4096)
        file.write(b"\xff" * (path.stat().st_size - 4096))


DAMAGE = {
    "json-garbage": (JSONFilePersistence, _overwrite),
    "json-not-utf8": (JSONFilePersistence, lambda path: path.write_bytes(b"\xff")),
    "json-extra-field": (JSONFilePersistence, _edit_json(unexpected=1)),
    "json-wrong-type": (JSONFilePersistence, _edit_json(ack_stage="late")),
    "json-list-token": (JSONFilePersistence, _edit_json(envelope={"idempotency_token": ["x"]})),
    "sqlite-garbage": (SQLitePersistence, _overwrite),
    "sqlite-page": (SQLitePersistence, _damage_page),
    "sqlite-time": (SQLitePersistence, _sql("UPDATE activity_records SET ts_ms = 'late'")),
    "sqlite-stage": (SQLitePersistence, _sql("UPDATE activity_records SET ack_stage = 'x'")),
    "sqlite-envelope": (SQLitePersistence, _sql("UPDATE activity_records SET envelope_json = '['")),
    "sqlite-not-utf8": (
        SQLitePersistence, _sql("UPDATE activity_records SET ack_note = CAST(x'ff' AS TEXT)")),
    "sqlite-columns": (
        SQLitePersistence,
        _sql("DROP TABLE activity_records", "CREATE TABLE activity_records (other TEXT)")),
}


@pytest.mark.parametrize("kind, damage", DAMAGE.values(), ids=DAMAGE)
def test_damaged_state_is_an_error_or_an_empty_start(tmp_path: Path, caplog, kind, damage) -> None:
    path = tmp_path / "activity"
    store = kind(str(path))
    buffer = PersistentActivityBuffer(persistence=store)
    _record(buffer, "m1")
    buffer.flush()
    if kind is SQLitePersistence:
        store.close()
    damage(path)

    before = path.read_bytes()
    with pytest.raises(ActivityBufferLoadError):
        _open(kind, path)
    assert path.read_bytes() == before

    empty = _open(kind, path, load_failure_mode="empty")
    assert _ids(empty) == []
    assert any("DEGRADED" in record.message for record in caplog.records)
    empty.flush()  # nothing was recorded, but the damaged state has to go
    assert _ids(_open(kind, path)) == []
    _record(empty, "m2")
    empty.flush()
    assert _ids(_open(kind, path)) == ["m2"]


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root can read it")
@pytest.mark.parametrize("mode", ["raise", "empty"])
def test_missing_permission_is_not_damage(backend, tmp_path: Path, mode) -> None:
    path = tmp_path / "activity"
    buffer = _open(backend, path)
    _record(buffer, "m1")
    buffer.flush()
    path.chmod(0)
    try:
        with pytest.raises((PermissionError, sqlite3.OperationalError)):
            _open(backend, path, load_failure_mode=mode)
    finally:
        path.chmod(0o600)
    assert _ids(_open(backend, path)) == ["m1"]


@pytest.mark.parametrize("mode", ["raise", "empty"])
def test_a_locked_database_is_not_damage(tmp_path: Path, monkeypatch, mode) -> None:
    path = tmp_path / "activity"
    buffer = _open(SQLitePersistence, path)
    _record(buffer, "m1")
    buffer.flush()
    store = SQLitePersistence(str(path))

    def locked():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "_connect", locked)
    with pytest.raises(sqlite3.OperationalError):
        PersistentActivityBuffer(persistence=store, load_failure_mode=mode)


@pytest.mark.parametrize("swap", ["deleted", "replaced"])
def test_a_swapped_file_gets_every_record_again(backend, tmp_path: Path, swap) -> None:
    path, other = tmp_path / "activity", tmp_path / "other"
    foreign = _open(backend, other)
    _record(foreign, "foreign")
    foreign.flush()
    if backend is SQLitePersistence:
        foreign._persistence.close()

    buffer = _open(backend, path)
    _record(buffer, "m1", "m2")
    buffer.flush()
    _finish(buffer, "m1")
    buffer.flush()
    if swap == "deleted":
        path.unlink()
    else:
        os.replace(other, path)
    _record(buffer, "m3")
    buffer.flush()
    _finish(buffer, "m2")
    buffer.flush()
    restored = _open(backend, path)
    assert [(r.message_id, r.ack_stage) for r in restored.recent()] == [
        ("m1", C.FULFILLED), ("m2", C.FULFILLED), ("m3", 0)
    ]
    if backend is SQLitePersistence:
        with sqlite3.connect(path) as connection:
            assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


def test_a_database_deleted_during_a_save_is_noticed(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "activity"
    buffer = _open(SQLitePersistence, path)
    _record(buffer, "m1")
    buffer.flush()
    store = buffer._persistence
    real = store._write

    def write(*args) -> None:
        real(*args)
        path.unlink()

    _record(buffer, "m2")
    monkeypatch.setattr(store, "_write", write)
    with pytest.raises(OSError, match="replaced"):
        buffer.flush()
    monkeypatch.undo()
    buffer.flush()
    assert _ids(_open(SQLitePersistence, path)) == ["m1", "m2"]


def test_a_full_save_that_fails_halfway_is_not_taken_for_complete(
    tmp_path: Path, monkeypatch
) -> None:
    path = tmp_path / "activity"
    buffer = _open(SQLitePersistence, path)
    _record(buffer, "m1", "m2")
    buffer.flush()
    path.unlink()

    def full_disk(*args) -> None:
        raise sqlite3.OperationalError("database or disk is full")

    _record(buffer, "m3")
    with monkeypatch.context() as broken:
        broken.setattr(buffer._persistence, "_write", full_disk)
        with pytest.raises(sqlite3.OperationalError):
            buffer.flush()
    assert path.exists()  # a new, empty database
    buffer.flush()
    assert _ids(_open(SQLitePersistence, path)) == ["m1", "m2", "m3"]


def test_clearing_removes_what_was_saved(backend, tmp_path: Path) -> None:
    path = tmp_path / "activity"
    buffer = _open(backend, path)
    _record(buffer, "m1")
    buffer.flush()
    buffer.clear()
    assert _ids(_open(backend, path)) == []
    _record(buffer, "m2")
    buffer.flush()
    assert _ids(_open(backend, path)) == ["m2"]
