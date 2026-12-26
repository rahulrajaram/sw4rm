"""State files: one process at a time, private, never silently emptied."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from sw4rm import constants as C
from sw4rm.activity_buffer import PersistentActivityBuffer
from sw4rm.persistence import ActivityBufferLoadError, JSONFilePersistence, SQLitePersistence
from sw4rm.policy_store import JSONFilePolicyStore
from sw4rm.policy_types import EffectivePolicy
from sw4rm.worktree_policies import WorktreePersistence

SDK = str(Path(__file__).resolve().parents[1])
posix = pytest.mark.skipif(os.name == "nt", reason="needs POSIX")

OTHER_PROCESS = """
import sys
from sw4rm import persistence
from sw4rm.activity_buffer import PersistentActivityBuffer

def report(action):
    try:
        action()
        print("ok", flush=True)
    except BaseException as exc:
        print(type(exc).__name__, exc, flush=True)

def start():
    global buffer
    buffer = PersistentActivityBuffer(persistence=getattr(persistence, sys.argv[2])(sys.argv[1]))

def save():
    buffer.record_outgoing({"message_id": "theirs"})
    buffer.flush()

for line in sys.stdin:
    report({"start": start, "save": save}[line.strip()])
"""


@pytest.fixture(params=[JSONFilePersistence, SQLitePersistence])
def backend(request):
    return request.param


@pytest.fixture
def other_process():
    running = []

    def start(path: Path, backend):
        process = subprocess.Popen(
            [sys.executable, "-c", OTHER_PROCESS, str(path), backend.__name__],
            env={**os.environ, "PYTHONPATH": SDK}, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )
        running.append(process)

        def ask(what: str) -> str:
            process.stdin.write(what + "\n")
            process.stdin.flush()
            # The buffer itself prints a line when it loads.
            return next(line for line in process.stdout if line[0] != "[").strip()

        ask.process = process
        return ask

    yield start
    for process in running:
        process.kill()
        process.communicate()


def _buffer(backend, path: Path, **options) -> PersistentActivityBuffer:
    return PersistentActivityBuffer(persistence=backend(str(path)), **options)


def _record(buffer, *message_ids: str) -> None:
    for message_id in message_ids:
        buffer.record_outgoing({"message_id": message_id, "payload": message_id.encode()})
    buffer.flush()


def _ids(buffer) -> list[str]:
    return [record.message_id for record in buffer.recent()]


@posix
def test_a_second_process_is_refused_until_the_first_ends(backend, tmp_path, other_process):
    path = tmp_path / "activity"
    ask = other_process(path, backend)
    assert ask("start") == "ok"
    assert ask("save") == "ok"
    with pytest.raises(BlockingIOError, match="Another process"):
        _buffer(backend, path)
    assert ask("save") == "ok"
    ask.process.kill()
    ask.process.wait()
    assert _ids(_buffer(backend, path)) == ["theirs"]


@posix
def test_the_claim_moves_to_each_new_file_and_ends_with_the_buffer(
    backend, tmp_path, other_process
):
    path = tmp_path / "activity"
    ask = other_process(path, backend)
    buffer = _buffer(backend, path)
    for message_id in ("a", "b"):
        _record(buffer, message_id)
        buffer._save_all = True  # the next save writes everything again
        buffer.flush()
        assert ask("start").startswith("BlockingIOError")
    del buffer
    assert ask("start") == "ok"


@posix
def test_two_processes_that_both_start_without_a_file(tmp_path, other_process):
    path = tmp_path / "activity.json"
    ask = other_process(path, JSONFilePersistence)
    assert ask("start") == "ok"
    ours = _buffer(JSONFilePersistence, path)
    assert ask("save") == "ok"
    with pytest.raises(BlockingIOError):
        _record(ours, "ours")
    ask.process.kill()
    ask.process.wait()
    with pytest.raises(FileExistsError):  # Saving would erase their record.
        ours.flush()
    assert _ids(_buffer(JSONFilePersistence, path)) == ["theirs"]


@posix
def test_a_forked_child_does_not_keep_the_file(tmp_path, other_process):
    path = tmp_path / "activity.json"
    buffer = _buffer(JSONFilePersistence, path)
    _record(buffer, "m1")
    read_end, write_end = os.pipe()
    child = os.fork()
    if child == 0:  # Only system calls, because the test runner has threads.
        os.close(write_end)
        os.read(read_end, 1)
        os._exit(0)
    try:
        del buffer
        assert other_process(path, JSONFilePersistence)("start") == "ok"
    finally:
        os.close(write_end)
        os.close(read_end)
        os.waitpid(child, 0)


@posix
def test_new_state_files_are_private_and_old_ones_keep_their_mode(tmp_path):
    before = os.umask(0o022)
    try:
        for backend in (JSONFilePersistence, SQLitePersistence):
            buffer = _buffer(backend, tmp_path / f"{backend.__name__}")
            _record(buffer, "m1")
            _record(buffer, "m2")
            files = {p.name: stat.S_IMODE(p.stat().st_mode) for p in tmp_path.iterdir()}
            assert set(files.values()) == {0o600}, files
        JSONFilePolicyStore(tmp_path).save_policy(EffectivePolicy(policy_id="p"))
        WorktreePersistence(str(tmp_path / "worktree.json")).save_binding(None)
    finally:
        os.umask(before)
    assert {stat.S_IMODE(p.stat().st_mode) for p in tmp_path.iterdir()} == {0o600}


def _with_journal(path: Path) -> Path:
    buffer = _buffer(JSONFilePersistence, path)
    _record(buffer, "m1")
    for message_id in ("m2", "m3", "m4"):
        _record(buffer, message_id)
    return Path(f"{path}.journal")


def test_an_unreadable_line_in_the_log_is_reported(tmp_path):
    path = tmp_path / "activity.json"
    journal = _with_journal(path)
    lines = journal.read_bytes().splitlines(keepends=True)
    for index in range(len(lines)):
        damaged = b"".join([*lines[:index], lines[index][5:], *lines[index + 1:]])
        journal.write_bytes(damaged)
        with pytest.raises(ActivityBufferLoadError):
            _buffer(JSONFilePersistence, path)
        assert journal.read_bytes() == damaged


@pytest.mark.parametrize("log_of, expected", [("new", {"m1", "m2"}), ("old", {"m1"})])
def test_files_of_the_other_sdks_load(tmp_path, log_of, expected):
    """They have no checksum and do not name the previous generation.

    A log of an old generation is what a crash between the two files leaves.
    """
    path = tmp_path / "activity.json"

    def record(message_id):
        return {
            "message_id": message_id, "direction": "in", "envelope": {"note": "\u00e9"},
            "ts_ms": 1, "ack_stage": 0, "error_code": 0, "ack_note": "",
        }

    path.write_text(json.dumps({
        "records": {"m1": record("m1")}, "order": ["m1"], "version": "1.0", "generation": "new",
    }))
    log = [{"generation": log_of, "version": "1.0"}, {"remove": [], "put": [record("m2")]}]
    Path(f"{path}.journal").write_text(
        "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in log), encoding="utf-8"
    )
    records, _ = JSONFilePersistence(str(path)).load_records()
    assert set(records) == expected


def test_a_leftover_log_is_ignored_whatever_its_version(tmp_path):
    path = tmp_path / "activity.json"
    buffer = _buffer(JSONFilePersistence, path)
    _record(buffer, "m1")
    _record(buffer, "m2")  # starts a log, which the next snapshot follows
    buffer._save_all = True
    buffer.flush()
    follows = json.loads(path.read_bytes())["follows"]
    assert follows
    Path(f"{path}.journal").write_text(json.dumps({"generation": follows, "version": "2.0"}) + "\n")
    records, _ = JSONFilePersistence(str(path)).load_records()
    assert set(records) == {"m1", "m2"}


@pytest.mark.parametrize("restored", ["older snapshot", "no snapshot", "older release"])
def test_a_log_that_belongs_to_another_snapshot_is_reported(tmp_path, restored):
    path = tmp_path / "activity.json"
    buffer = _buffer(JSONFilePersistence, path)
    _record(buffer, "m1")
    backup = path.read_bytes()
    for _ in range(2):  # two snapshots later, with changes in the log
        buffer._save_all = True
        buffer.flush()
    _record(buffer, "m2")
    if restored == "no snapshot":
        path.unlink()
    elif restored == "older snapshot":
        path.write_bytes(backup)
    else:
        old = json.loads(backup)
        del old["generation"], old["follows"]
        path.write_text(json.dumps(old))
    journal = Path(f"{path}.journal").read_bytes()
    with pytest.raises(ActivityBufferLoadError, match="another snapshot"):
        _buffer(JSONFilePersistence, path)
    assert Path(f"{path}.journal").read_bytes() == journal


def test_files_of_a_newer_version_are_refused_and_kept(backend, tmp_path):
    path = tmp_path / "activity"
    store = backend(str(path))
    buffer = PersistentActivityBuffer(persistence=store)
    _record(buffer, "m1")
    if backend is JSONFilePersistence:
        path.write_text(json.dumps({**json.loads(path.read_text()), "version": "99"}))
    else:
        store.close()
        with sqlite3.connect(path) as connection:
            connection.execute("PRAGMA user_version = 99")
        connection.close()
    before = path.read_bytes()
    with pytest.raises(ActivityBufferLoadError, match="99.*newer"):
        _buffer(backend, path)
    assert path.read_bytes() == before


def test_an_empty_start_keeps_the_damaged_files(backend, tmp_path, caplog):
    path = tmp_path / "activity"
    path.write_bytes(b"damaged " * 1000)
    for message_id in ("m1", "m2"):
        buffer = _buffer(backend, path, load_failure_mode="empty")
        _record(buffer, message_id)
        if backend is SQLitePersistence:
            buffer._persistence.close()
        path.write_bytes(b"damaged " * 1000)
        for side in ("-wal", "-shm", ".journal"):
            Path(f"{path}{side}").unlink(missing_ok=True)
    _buffer(backend, path, load_failure_mode="empty")
    kept = sorted(p for p in tmp_path.iterdir() if ".damaged-" in p.name)
    assert [p.read_bytes() for p in kept] == [b"damaged " * 1000] * 3
    assert all(str(p) in caplog.text for p in kept)


@pytest.mark.parametrize("text", ["\U0001f600", "e\u0301 is not \u00e9", "two\nlines\u2028\r\n"])
def test_text_is_the_same_after_a_restart(backend, tmp_path, text):
    path = tmp_path / "activity"
    buffer = _buffer(backend, path)
    buffer.record_outgoing({"message_id": text, "note": text, "payload": text})
    buffer.flush()
    buffer.ack({"ack_for_message_id": text, "ack_stage": C.READ, "note": text})
    buffer.flush()  # through the log
    record = _buffer(backend, path).get(text)
    assert (record.envelope["note"], record.envelope["payload"], record.ack_note) == (text,) * 3


def test_a_copy_of_both_files_loads(tmp_path):
    path = tmp_path / "activity.json"
    journal = _with_journal(path)
    shutil.copy(path, tmp_path / "copy")
    shutil.copy(journal, tmp_path / "copy.journal")
    assert _ids(_buffer(JSONFilePersistence, tmp_path / "copy")) == ["m1", "m2", "m3", "m4"]


AFTER_FORK = """
import os, sys
from sw4rm.activity_buffer import PersistentActivityBuffer
from sw4rm import persistence

store = getattr(persistence, sys.argv[2])(sys.argv[1])
buffer = PersistentActivityBuffer(persistence=store)
buffer.record_outgoing({"message_id": "parent"})
buffer.flush()
getattr(store, "close", int)()  # SQLite connections do not survive a fork
read_end, write_end = os.pipe()
if os.fork():
    os._exit(0)
os.close(write_end)
os.read(read_end, 1)  # returns when the parent has ended
for number in (1, 2):
    buffer._save_all = sys.argv[3] == "everything"
    buffer.record_outgoing({"message_id": f"child{number}"})
    buffer.flush()
print("saved", flush=True)
sys.stdin.read()
"""


@posix
@pytest.mark.parametrize("what", ["everything", "changes"])
def test_a_forked_child_that_saves_claims_the_file(backend, tmp_path, what):
    path = tmp_path / "activity"
    process = subprocess.Popen(
        [sys.executable, "-c", AFTER_FORK, str(path), backend.__name__, what],
        env={**os.environ, "PYTHONPATH": SDK}, text=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    try:
        assert "saved\n" in process.stdout
        with pytest.raises(BlockingIOError):
            _buffer(backend, path)
    finally:
        process.stdin.close()  # ends the child
        assert process.stdout.read() == ""
        process.stdout.close()
        process.wait()
    assert _ids(_buffer(backend, path)) == ["parent", "child1", "child2"]


@posix
def test_a_failed_save_keeps_the_claim(tmp_path, other_process, monkeypatch):
    path = tmp_path / "activity.json"
    buffer = _buffer(JSONFilePersistence, path)
    _record(buffer, "m1")

    def refuse(*args):
        raise OSError("no rename")

    with monkeypatch.context() as broken:
        broken.setattr(os, "replace", refuse)
        buffer._save_all = True
        with pytest.raises(OSError, match="no rename"):
            _record(buffer, "m2")
    assert other_process(path, JSONFilePersistence)("start").startswith("BlockingIOError")
    _record(buffer, "m3")
    assert _ids(_buffer(JSONFilePersistence, path)) == ["m1", "m2", "m3"]


def test_a_cleared_store_does_not_replace_a_file_made_since(tmp_path):
    path = tmp_path / "activity.json"
    buffer = _buffer(JSONFilePersistence, path)
    _record(buffer, "m1")
    buffer._persistence.clear()
    path.write_text("somebody else's")
    with pytest.raises(FileExistsError):
        _record(buffer, "m2")
    assert path.read_text() == "somebody else's"
    path.unlink()
    buffer.flush()
    assert _ids(_buffer(JSONFilePersistence, path)) == ["m1", "m2"]


def test_a_failed_record_of_an_older_release_is_finished(backend, tmp_path):
    """Releases up to 0.6.0 stored FAILED as 10, the number of the agent state."""
    path = tmp_path / "activity"
    buffer = _buffer(backend, path)
    _record(buffer, "old")
    buffer.get("old").ack_stage = 10
    buffer._save_all = True
    buffer.flush()
    del buffer
    buffer = _buffer(backend, path, max_items=1, evict_finished=True)
    assert buffer.get("old").ack_stage == 5
    _record(buffer, "new")
    assert _ids(buffer) == ["new"]
