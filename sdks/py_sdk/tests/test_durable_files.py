"""Every JSON store replaces its file so that a crash cannot damage it."""
from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from sw4rm.persistence import JSONFilePersistence
from sw4rm.policy_store import JSONFilePolicyStore
from sw4rm.policy_types import EffectivePolicy
from sw4rm.secrets.backends.file_backend import FileBackend
from sw4rm.secrets.types import Scope, SecretKey, SecretValue
from sw4rm.worktree_policies import WorktreePersistence


def _activity(directory: Path):
    store = JSONFilePersistence(str(directory / "activity.json"))
    return lambda: store.save_records({}, [])


def _worktree(directory: Path):
    store = WorktreePersistence(str(directory / "worktree.json"))
    return lambda: store.save_binding(None)


def _policy(directory: Path):
    store = JSONFilePolicyStore(directory)
    return lambda: store.save_policy(EffectivePolicy(policy_id="p"))


def _secrets(directory: Path):
    store = FileBackend(directory / "secrets.json")
    return lambda: store.set(Scope(None), SecretKey("k"), SecretValue("v"))


@pytest.fixture(params=[_activity, _worktree, _policy, _secrets])
def save(request, tmp_path: Path):
    save = request.param(tmp_path)
    save()
    return save


def test_file_is_on_disk_before_it_replaces_the_old_one(save, monkeypatch) -> None:
    events: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd: int) -> None:
        events.append("sync directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "sync file")
        real_fsync(fd)

    def replace(source, target) -> None:
        events.append("replace")
        real_replace(source, target)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    save()
    assert events == ["sync file", "replace", "sync directory"]


def test_failed_save_keeps_the_old_file(save, tmp_path: Path, monkeypatch) -> None:
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}

    def full_disk(fd: int) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", full_disk)
    with pytest.raises(OSError):
        save()
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before
