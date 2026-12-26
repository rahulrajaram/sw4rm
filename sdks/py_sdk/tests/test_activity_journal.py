"""Saving one ACK stores one record, and a crash at any point keeps saved ACKs."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from sw4rm import constants as C
from sw4rm.ack_integration import ACKLifecycleManager
from sw4rm.activity_buffer import PersistentActivityBuffer
from sw4rm.persistence import ActivityBufferLoadError, JSONFilePersistence, SQLitePersistence


@pytest.fixture(params=[JSONFilePersistence, SQLitePersistence])
def backend(request):
    return request.param


def _open(backend, path: Path, **options) -> PersistentActivityBuffer:
    return PersistentActivityBuffer(persistence=backend(str(path)), **options)


def _filled(path: Path, count: int, backend=JSONFilePersistence, **options):
    buffer = _open(backend, path, **options)
    for i in range(count):
        buffer.record_incoming({"message_id": f"m{i}", "payload": b"\x00" * 200})
    buffer.flush()
    return buffer


def _ack(buffer, message_id: str, stage: int = C.FULFILLED) -> None:
    buffer.ack({"ack_for_message_id": message_id, "ack_stage": stage})
    buffer.flush()


def _stages(buffer) -> dict[str, int]:
    return {rec.message_id: rec.ack_stage for rec in buffer.recent(10_000)}


def _journal(path: Path) -> Path:
    return Path(f"{path}.journal")


def test_an_ack_writes_its_own_record_only(tmp_path: Path) -> None:
    path = tmp_path / "activity.json"
    buffer = _filled(path, 1000)
    snapshot = path.read_bytes()
    _ack(buffer, "m500")
    assert path.read_bytes() == snapshot
    assert _journal(path).stat().st_size < 1000
    assert _stages(_open(JSONFilePersistence, path))["m500"] == C.FULFILLED


def test_total_bytes_written_stay_proportional_to_the_changes(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "activity.json"
    buffer = _filled(path, 500)
    snapshot_size = path.stat().st_size
    replaced = []
    real = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: (replaced.append(b), real(a, b)))
    for i in range(2000):
        _ack(buffer, f"m{i % 500}", C.READ)
        if _journal(path).exists():  # a new snapshot removes it
            assert _journal(path).stat().st_size < 2 * snapshot_size
    # Rewriting per ACK would replace the snapshot 2,000 times.
    assert 1 <= len(replaced) <= 10
    assert set(_stages(_open(JSONFilePersistence, path)).values()) == {C.READ}


def test_changes_restore_exactly_what_the_buffer_held(backend, tmp_path: Path) -> None:
    path = tmp_path / "activity"
    buffer = _filled(path, 4, backend, max_items=4, evict_finished=True)
    _ack(buffer, "m1")
    buffer.record_outgoing({"message_id": "new", "payload": b"\xff"})  # drops m1
    buffer.update_state("m2", C.READ_ENVELOPE)
    buffer.record_incoming({"message_id": "m0", "payload": b"again"})  # keeps its place
    buffer.flush()
    restored = _open(backend, path, max_items=4)
    assert [r.to_dict() for r in restored.recent()] == [r.to_dict() for r in buffer.recent()]
    assert [r.message_id for r in restored.recent()] == ["m0", "m2", "m3", "new"]


def test_a_dropped_record_that_returns_goes_last(backend, tmp_path: Path) -> None:
    path = tmp_path / "activity"
    buffer = _filled(path, 3, backend, max_items=3, evict_finished=True)
    _ack(buffer, "m0")
    buffer.record_incoming({"message_id": "x"})
    _ack(buffer, "m1")
    buffer.record_incoming({"message_id": "m0"})
    buffer.flush()
    restored = _open(backend, path, max_items=3)
    assert [r.message_id for r in restored.recent()] == ["m2", "x", "m0"]


def test_every_cut_in_the_log_loses_only_the_unfinished_save(tmp_path: Path) -> None:
    path = tmp_path / "activity.json"
    buffer = _filled(path, 3)
    ends = []
    for i in range(3):
        _ack(buffer, f"m{i}")
        ends.append(_journal(path).stat().st_size)
    log = _journal(path).read_bytes()
    for cut in range(len(log) + 1):
        copy = tmp_path / "copy.json"
        shutil.copy(path, copy)
        _journal(copy).write_bytes(log[:cut])
        restored = _open(JSONFilePersistence, copy)
        done = sum(end <= cut for end in ends)
        assert list(_stages(restored).values()) == [C.FULFILLED] * done + [0] * (3 - done)
        # Saving must work again after the damage, and must not follow half a line.
        restored.record_incoming({"message_id": "later"})
        _ack(restored, "later", C.REJECTED)
        assert _stages(_open(JSONFilePersistence, copy))["later"] == C.REJECTED


def test_damage_inside_the_log_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "activity.json"
    buffer = _filled(path, 2)
    _ack(buffer, "m0")
    _ack(buffer, "m1")
    header, first, second, _ = _journal(path).read_bytes().split(b"\n")
    for lines in ([header, b"{", second], [b"{}", first], [header, b"[]"],
                  [header, b'{"remove":[],"put":[{}]}']):
        _journal(path).write_bytes(b"\n".join([*lines, b""]))
        with pytest.raises(ActivityBufferLoadError):
            _open(JSONFilePersistence, path)


@pytest.mark.parametrize("damage", [lambda log: log + b"{\n", lambda log: b"{}\n" + log])
def test_starting_empty_after_damage_does_not_bring_old_records_back(
    tmp_path: Path, damage
) -> None:
    path = tmp_path / "activity.json"
    buffer = _filled(path, 2)
    _ack(buffer, "m0")
    _journal(path).write_bytes(damage(_journal(path).read_bytes()))
    empty = _open(JSONFilePersistence, path, load_failure_mode="empty")
    empty.record_incoming({"message_id": "new"})
    empty.flush()
    assert [r.message_id for r in _open(JSONFilePersistence, path).recent()] == ["new"]


def test_a_log_from_an_earlier_snapshot_is_ignored(tmp_path: Path) -> None:
    """The state after a crash between writing a snapshot and starting its log."""
    path = tmp_path / "activity.json"
    buffer = _filled(path, 2)
    _ack(buffer, "m0", C.RECEIVED)
    stale = _journal(path).read_bytes()
    records, order = JSONFilePersistence(str(path)).load_records()
    records["m0"]["ack_stage"] = C.FULFILLED
    JSONFilePersistence(str(path)).save_records(records, order)
    _journal(path).write_bytes(stale)
    restored = _open(JSONFilePersistence, path)
    assert _stages(restored)["m0"] == C.FULFILLED
    _ack(restored, "m1")
    assert _stages(_open(JSONFilePersistence, path)) == {"m0": C.FULFILLED, "m1": C.FULFILLED}


def test_a_snapshot_from_an_older_release_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "activity.json"
    _filled(path, 2)
    old = json.loads(path.read_text())
    del old["generation"]
    path.write_text(json.dumps(old))
    buffer = _open(JSONFilePersistence, path)
    _ack(buffer, "m0")
    _ack(buffer, "m1")
    assert set(_stages(_open(JSONFilePersistence, path)).values()) == {C.FULFILLED}


@pytest.mark.parametrize("lost", ["snapshot", "journal"])
def test_a_file_deleted_while_running_is_written_again(tmp_path: Path, lost: str) -> None:
    path = tmp_path / "activity.json"
    buffer = _filled(path, 2)
    _ack(buffer, "m0")
    (path if lost == "snapshot" else _journal(path)).unlink()
    _ack(buffer, "m1")
    assert set(_stages(_open(JSONFilePersistence, path)).values()) == {C.FULFILLED}


def test_a_failed_save_raises_and_the_next_one_stores_it(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "activity.json"
    buffer = _filled(path, 2)
    _ack(buffer, "m0")
    with monkeypatch.context() as broken:
        broken.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(OSError):
            _ack(buffer, "m1")
    buffer.flush()
    assert set(_stages(_open(JSONFilePersistence, path)).values()) == {C.FULFILLED}


def test_an_ack_is_on_disk_when_flush_returns(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "activity.json"
    buffer = _filled(path, 2)
    _ack(buffer, "m0")
    synced = []
    real = os.fsync

    def fsync(fd: int) -> None:
        real(fd)
        synced.append((os.fstat(fd).st_ino, os.fstat(fd).st_size))

    monkeypatch.setattr(os, "fsync", fsync)
    _ack(buffer, "m1")
    log = _journal(path).stat()
    assert synced == [(log.st_ino, log.st_size)]


def test_a_backend_without_save_changes_still_gets_everything(tmp_path: Path) -> None:
    class Custom:
        saved: list = []

        def load_records(self):
            return {}, []

        def save_records(self, records, order):
            self.saved.append((sorted(records), order))

    buffer = PersistentActivityBuffer(persistence=Custom())
    for mid in ("a", "b"):
        buffer.record_incoming({"message_id": mid})
        buffer.flush()
    assert Custom.saved == [(["a"], ["a"]), (["a", "b"], ["a", "b"])]


def test_a_save_during_a_send_does_not_lose_the_send_result(tmp_path: Path) -> None:
    path = tmp_path / "activity.json"
    buffer = _filled(path, 1)

    def send(envelope):
        buffer.flush()  # as another thread finishing its own message would
        return SimpleNamespace(accepted=False, reason="no room")

    manager = ACKLifecycleManager(SimpleNamespace(send_message=send), buffer, "agent")
    manager.send_message_with_ack({"message_id": "sent"})
    assert _stages(_open(JSONFilePersistence, path))["sent"] == C.REJECTED


def test_a_rejected_record_leaves_the_store_usable(backend, tmp_path: Path) -> None:
    path = tmp_path / "activity"
    buffer = _filled(path, 1, backend)
    buffer.record_incoming({"message_id": "bad", "value": object()})
    with pytest.raises(TypeError):
        _ack(buffer, "m0")
    buffer.record_incoming({"message_id": "bad", "value": 1})
    buffer.flush()
    assert _stages(_open(backend, path)) == {"m0": C.FULFILLED, "bad": 0}


def test_a_log_that_extends_the_snapshot_is_read_even_if_that_names_itself_as_previous(tmp_path):
    path = tmp_path / "activity.json"
    _ack(_filled(path, 2), "m1")
    snapshot = json.loads(path.read_text())
    path.write_text(json.dumps({**snapshot, "follows": snapshot["generation"]}))
    assert _stages(_open(JSONFilePersistence, path))["m1"] == C.FULFILLED
