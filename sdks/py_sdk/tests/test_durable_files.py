"""Every JSON store replaces its file so that a crash cannot damage it."""
from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from sw4rm._files import replace_file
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


@pytest.mark.skipif(os.name == "nt", reason="needs symbolic links")
def test_secrets_do_not_follow_a_swapped_temporary_file(tmp_path: Path, monkeypatch) -> None:
    store = FileBackend(tmp_path / "private" / "secrets.json")
    outside = tmp_path / "outside"
    outside.write_text("")
    real = os.open

    def swapped(path, flags, *args, **options):
        fd = real(path, flags, *args, **options)
        if flags & os.O_CREAT:
            os.unlink(path)
            os.symlink(outside, path)
        return fd

    monkeypatch.setattr(os, "open", swapped)
    store.set(Scope(None), SecretKey("k"), SecretValue("hidden"))
    assert outside.read_text() == ""


@pytest.mark.parametrize("fail", [False, True])
def test_a_target_named_tmp_is_replaced_safely(tmp_path: Path, monkeypatch, fail) -> None:
    path = tmp_path / "state.tmp"
    path.write_text("old")

    def fsync(fd: int) -> None:
        assert path.read_text() == "old"
        if fail:
            raise OSError("disk full")
        monkeypatch.undo()

    monkeypatch.setattr(os, "fsync", fsync)
    if fail:
        with pytest.raises(OSError):
            replace_file(path, "new")
    else:
        replace_file(path, "new")
    assert path.read_text() == ("old" if fail else "new")
    assert list(tmp_path.iterdir()) == [path]


def test_two_writers_do_not_share_a_temporary_file(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "state.json"
    real = os.replace

    def replace(source, target) -> None:
        monkeypatch.undo()
        replace_file(path, "second")  # another writer gets in between
        real(source, target)

    monkeypatch.setattr(os, "replace", replace)
    replace_file(path, "first")
    assert path.read_text() == "first"
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX permissions")
@pytest.mark.parametrize("mode", [0o600, 0o640, 0o664])
def test_a_replaced_file_keeps_its_permissions(tmp_path: Path, mode) -> None:
    path = tmp_path / "state.json"
    path.write_text("old")
    path.chmod(mode)
    replace_file(path, "new")
    assert stat.S_IMODE(path.stat().st_mode) == mode


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX permissions")
def test_secrets_stay_private(tmp_path: Path) -> None:
    path = tmp_path / "secrets.json"
    store = FileBackend(path)
    path.chmod(0o644)
    store.set(Scope(None), SecretKey("k"), SecretValue("v"))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
