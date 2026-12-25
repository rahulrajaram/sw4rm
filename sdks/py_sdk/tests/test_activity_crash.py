"""A process killed at any step of a save keeps everything already flushed."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from sw4rm import constants as C
from sw4rm.activity_buffer import PersistentActivityBuffer
from sw4rm.persistence import JSONFilePersistence, SQLitePersistence

pytestmark = pytest.mark.skipif(os.name == "nt", reason="needs SIGKILL")

# Flushes "saved" with its ACK, then dies at step argv[4] of the next save.
CHILD = """
import os, signal, sys
from sw4rm import _activity_journal, _files, persistence
from sw4rm.activity_buffer import PersistentActivityBuffer

path, kind, full, last = sys.argv[1], sys.argv[2], sys.argv[3] == "full", int(sys.argv[4])
store = getattr(persistence, kind)(path)
buffer = PersistentActivityBuffer(persistence=store)
buffer.record_outgoing({"message_id": "saved", "payload": b"kept"})
buffer.flush()
buffer.ack({"ack_for_message_id": "saved", "ack_stage": 3})
buffer.flush()
print("FLUSHED", flush=True)

steps = 0
def step():
    global steps
    steps += 1
    if steps == last:
        os.kill(os.getpid(), signal.SIGKILL)

def stepping(real):
    def call(*args, **options):
        step()
        result = real(*args, **options)
        step()
        return result
    return call

for name in ("open", "fsync", "replace", "unlink"):
    setattr(os, name, stepping(getattr(os, name)))
real_fdopen = os.fdopen
def fdopen(*args, **options):
    file = real_fdopen(*args, **options)
    write = file.write
    def in_halves(text):
        write(text[: len(text) // 2])
        file.flush()
        step()
        write(text[len(text) // 2 :])
    file.write = in_halves
    return file
os.fdopen = fdopen

if full:
    store.save_changes = lambda changed, removed: False
buffer.record_outgoing({"message_id": "next"})
buffer.flush()
print("DONE", steps, flush=True)
"""


def _run(path: Path, kind: str, save: str, last: int) -> subprocess.CompletedProcess:
    sdk = str(Path(__file__).resolve().parents[1])
    return subprocess.run(
        [sys.executable, "-c", CHILD, str(path), kind, save, str(last)],
        env={**os.environ, "PYTHONPATH": sdk}, capture_output=True, text=True, timeout=60,
    )


@pytest.mark.parametrize("save", ["changes", "full"])
def test_a_kill_at_any_step_keeps_what_was_flushed(tmp_path: Path, save) -> None:
    complete = _run(tmp_path / "complete.json", "JSONFilePersistence", save, 0)
    assert complete.returncode == 0, complete.stderr
    steps = int(complete.stdout.split()[-1])
    assert steps >= 5
    outcomes = set()
    for last in range(1, steps + 1):
        path = tmp_path / f"{last}.json"
        killed = _run(path, "JSONFilePersistence", save, last)
        assert killed.returncode == -signal.SIGKILL, killed.stderr
        assert "FLUSHED" in killed.stdout and "DONE" not in killed.stdout
        restored = PersistentActivityBuffer(persistence=JSONFilePersistence(str(path)))
        saved = restored.get("saved")
        assert (saved.envelope["payload"], saved.ack_stage) == (b"kept", C.FULFILLED), last
        outcomes.add(tuple(record.message_id for record in restored.recent()))
        restored.record_incoming({"message_id": "later"})
        restored.flush()
        again = PersistentActivityBuffer(persistence=JSONFilePersistence(str(path)))
        assert [r.message_id for r in again.recent()] == [r.message_id for r in restored.recent()]
    # Both sides of the moment that makes the new save count were tried.
    assert outcomes == {("saved",), ("saved", "next")}


def test_a_kill_keeps_flushed_sqlite_rows(tmp_path: Path) -> None:
    path = tmp_path / "activity.sqlite3"
    child = CHILD.replace(
        "buffer.flush()\nprint(\"DONE\"",
        "store._writer.set_trace_callback("
        "lambda sql: sql.startswith('COMMIT') and os.kill(os.getpid(), signal.SIGKILL))\n"
        "buffer.flush()\nprint(\"DONE\"",
    )
    assert child != CHILD
    sdk = str(Path(__file__).resolve().parents[1])
    killed = subprocess.run(
        [sys.executable, "-c", child, str(path), "SQLitePersistence", "changes", "0"],
        env={**os.environ, "PYTHONPATH": sdk}, capture_output=True, text=True, timeout=60,
    )
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    restored = PersistentActivityBuffer(persistence=SQLitePersistence(str(path)))
    assert [(r.message_id, r.ack_stage) for r in restored.recent()] == [("saved", C.FULFILLED)]
